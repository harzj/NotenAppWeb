import io
import json
import os
import copy
import random
import re
import zipfile
from datetime import date, datetime
from flask import (
    Blueprint, render_template, redirect, url_for,
    flash, request, session, send_file, abort, jsonify, current_app,
)
from flask_login import login_required, current_user
from app.excel.reader import load_gradebook, ExcelReadError, schuljahr_from_date, parse_korn_csv, korn_class_sort_key
from app.excel.writer import build_gradebook
from app.excel import schema as S
from app.excel.legacy_reader import probe_legacy_file, import_legacy_file
from app.excel.notendatei_reader import read_notendatei, is_notendatei
from app.grades.forms import (
    UploadForm, StammdatenForm, AustrittForm, AufnahmeForm, NewLNForm, MoodleImportForm,
    NotendateiImportForm, ExportForm, KlassenEinstellungenForm, GLN_SLOT_CHOICES,
    HJ_CHOICES, SL_CHOICES, LN_TYP_CHOICES,
)
from app.grades import moodle as moodle_parser
from app.grades import buch as buch_import
from app.grades import berechnung
from app.grades import gewichtung as gewichtung_ui
from app.grades.ln_statistik import afb_statistik, aufgaben_statistik
from app.auth import dateilogin
from app.grades import ablage
from app.grades import abgleich
from app.grades.aufgaben import sanitize_node, generate_labels, get_leaves, tree_to_flat, flat_to_tree, calc_max
from app.pdf.generator import generate_pdf, generate_sl_zettel_pdf, generate_ln_zettel_pdf

grades_bp = Blueprint("grades", __name__, template_folder="../templates/grades")

# A session can hold several open classes/courses at once ("Sammlung").
GRADEBOOKS_KEY = "gradebooks"            # list[dict]: all classes currently open in this session
ACTIVE_IDX_KEY = "active_gradebook_idx"  # int: index into GRADEBOOKS_KEY of the class shown in the UI
_SOURCE_PW_KEY = "_gradebook_source_pw"  # remembers the (shared) password files were loaded/exported with
_DEMO_SOURCE_FILENAME = "Noten_demo_klasse.xlsx"
_DEMO_SAMPLE_PASSWORD_FALLBACK = "test"


# ── Helpers ───────────────────────────────────────────────────────────────────

def _get_gradebooks() -> list[dict]:
    """Return all classes/courses currently open in this session."""
    return session.get(GRADEBOOKS_KEY, [])


def _get_active_index() -> int:
    books = _get_gradebooks()
    if not books:
        return 0
    idx = session.get(ACTIVE_IDX_KEY, 0)
    return idx if 0 <= idx < len(books) else 0


def _get_gradebook() -> dict | None:
    """Return the class/course currently shown in the UI, or None if nothing is open."""
    books = _get_gradebooks()
    if not books:
        return None
    return books[_get_active_index()]


def _save_gradebook(data: dict) -> None:
    """Save changes made to the currently active class."""
    _sort_stammdaten(data)
    books = _get_gradebooks()
    idx = _get_active_index()
    if books:
        books[idx] = data
    else:
        books = [data]
        idx = 0
    session[GRADEBOOKS_KEY] = books
    session[ACTIVE_IDX_KEY] = idx
    session.modified = True


def _add_gradebook(data: dict) -> int:
    """Append a new class/course to the open collection and make it the active one."""
    data.pop("_zugang", None)
    _sort_stammdaten(data)
    books = _get_gradebooks()
    books.append(data)
    session[GRADEBOOKS_KEY] = books
    session[ACTIVE_IDX_KEY] = len(books) - 1
    session.modified = True
    return len(books) - 1


def _replace_all_gradebooks(data_list: list[dict]) -> None:
    """Discard all open classes and replace them with a new set (e.g. from a .zip import)."""
    for d in data_list:
        d.pop("_zugang", None)
        _sort_stammdaten(d)
    session[GRADEBOOKS_KEY] = data_list
    session[ACTIVE_IDX_KEY] = 0
    session.modified = True


def _set_active_index(idx: int) -> None:
    if 0 <= idx < len(_get_gradebooks()):
        session[ACTIVE_IDX_KEY] = idx
        session.modified = True


def _close_all_gradebooks() -> None:
    session.pop(GRADEBOOKS_KEY, None)
    session.pop(ACTIVE_IDX_KEY, None)
    session.modified = True


def _set_source_password(password: str | None) -> None:
    """Remember the password files are loaded/exported with (shared across all open classes)."""
    session[_SOURCE_PW_KEY] = password
    session.modified = True


def _clear_source_password() -> None:
    session.pop(_SOURCE_PW_KEY, None)
    session.modified = True


def _demo_name_pairs(n: int) -> list[tuple[str, str]]:
    first_names = [
        "Ari", "Bela", "Caro", "Dario", "Ena", "Faro", "Gina", "Hedi", "Ivo", "Jona",
        "Kira", "Lino", "Mila", "Nerio", "Ona", "Pia", "Quin", "Raya", "Sami", "Tino",
        "Uma", "Vito", "Weya", "Xeno", "Yara", "Zimo", "Alma", "Bino", "Cira", "Demi",
        "Elin", "Fino", "Goro", "Hava", "Ilan", "Jari", "Keno", "Luma", "Miro", "Navi",
    ]
    last_names = [
        "Sonnenfeld", "Morgenstern", "Wolkenberg", "Talwind", "Lichtau", "Farnheim", "Bergquell", "Nebelhain",
        "Sternwald", "Mondenfels", "Rosenquarz", "Kieselhain", "Silbersee", "Dornbach", "Amselgrund", "Flussberg",
        "Wiesenau", "Schimmer", "Birkenweg", "Adlerquell", "Kornfeld", "Feuerbach", "Kupferhain", "Nachtigall",
        "Winterborn", "Sommerfeld", "Eichenau", "Blaustein", "Lindenfels", "Sturmtal", "Goldbach", "Falkenried",
        "Regenwald", "Sandberg", "Tautropf", "Waldhauch", "Seidenberg", "Tannenhof", "Nordlicht", "Westwind",
    ]
    combos = [(ln, fn) for ln in last_names for fn in first_names]
    random.shuffle(combos)
    return combos[:n]


def _replace_student_names(node, name_map: dict[str, str]):
    if isinstance(node, dict):
        out = {}
        for key, value in node.items():
            new_key = name_map.get(key, key) if isinstance(key, str) else key
            out[new_key] = _replace_student_names(value, name_map)
        return out
    if isinstance(node, list):
        return [_replace_student_names(item, name_map) for item in node]
    if isinstance(node, str):
        return name_map.get(node, node)
    return node


def _shuffle_ln_student_payloads(data: dict) -> None:
    for ln in data.get("leistungsnachweise", []):
        schueler = ln.get("schueler")
        if not isinstance(schueler, list) or len(schueler) < 2:
            continue
        payloads = []
        for entry in schueler:
            if not isinstance(entry, dict):
                payloads = []
                break
            payload = {k: copy.deepcopy(v) for k, v in entry.items() if k != "name"}
            payloads.append(payload)
        if len(payloads) < 2:
            continue
        random.shuffle(payloads)
        for entry, payload in zip(schueler, payloads):
            for key in list(entry.keys()):
                if key != "name":
                    entry.pop(key)
            entry.update(payload)


def _shuffle_name_keyed_values(node, valid_names: set[str]) -> None:
    if isinstance(node, dict):
        str_keys = [k for k in node.keys() if isinstance(k, str)]
        if len(str_keys) >= 2 and all(k in valid_names for k in str_keys):
            values = [copy.deepcopy(node[k]) for k in str_keys]
            random.shuffle(values)
            for key, value in zip(str_keys, values):
                node[key] = value
        for value in node.values():
            _shuffle_name_keyed_values(value, valid_names)
    elif isinstance(node, list):
        for item in node:
            _shuffle_name_keyed_values(item, valid_names)


def _build_anonymized_demo_data(source_data: dict) -> dict:
    demo_data = copy.deepcopy(source_data)
    stammdaten = demo_data.get("stammdaten", [])
    if not isinstance(stammdaten, list) or not stammdaten:
        return demo_data

    pairs = _demo_name_pairs(len(stammdaten))
    name_map = {}
    for student, (nachname, vorname) in zip(stammdaten, pairs):
        old_full = f"{student.get('nachname', '').strip()}, {student.get('vorname', '').strip()}"
        student["nachname"] = nachname
        student["vorname"] = vorname
        if old_full.strip(", "):
            name_map[old_full] = f"{nachname}, {vorname}"

    demo_data = _replace_student_names(demo_data, name_map)
    _shuffle_ln_student_payloads(demo_data)

    new_name_set = {
        f"{s.get('nachname', '').strip()}, {s.get('vorname', '').strip()}"
        for s in demo_data.get("stammdaten", [])
    }
    _shuffle_name_keyed_values(demo_data, {n for n in new_name_set if n.strip(", ")})
    return demo_data


def _load_demo_source_data() -> tuple[dict | None, str | None, str | None]:
    """Return (data, source_file_name, error_message)."""
    root_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    source_path = os.path.join(root_dir, _DEMO_SOURCE_FILENAME)
    if not os.path.exists(source_path):
        return None, None, (
            f"Die bereitgestellte Demo-Quelldatei '{_DEMO_SOURCE_FILENAME}' wurde im Projektroot nicht gefunden."
        )

    try:
        with open(source_path, "rb") as f:
            file_bytes = f.read()
        try:
            data = load_gradebook(file_bytes, None)
        except ExcelReadError as e:
            if "passwortgesch" not in str(e).lower():
                raise
            data = load_gradebook(file_bytes, _DEMO_SAMPLE_PASSWORD_FALLBACK)

        if data.get("stammdaten") or data.get("leistungsnachweise"):
            return data, _DEMO_SOURCE_FILENAME, None

        return None, None, (
            f"Die bereitgestellte Datei '{_DEMO_SOURCE_FILENAME}' enthält keine Schüler und keine Leistungsnachweise."
        )
    except Exception as e:
        return None, None, (
            f"Die bereitgestellte Datei '{_DEMO_SOURCE_FILENAME}' konnte nicht gelesen werden: {e}"
        )


def _student_status_norm(student: dict) -> str:
    return str(student.get("status") or "").strip().lower()


def _student_is_ausgeschieden(student: dict) -> bool:
    return _student_status_norm(student) == S.SD_STATUS_AUSGESCHIEDEN.lower()


def _student_is_currently_active(student: dict) -> bool:
    return not _student_is_ausgeschieden(student)


def _sl_key_to_hj(sl_key: str | None) -> str | None:
    if sl_key in ("SL1", "SL2"):
        return "HJ1"
    if sl_key in ("SL3", "SL4"):
        return "HJ2"
    return None


def _ln_target_hj(ln: dict) -> str | None:
    if ln.get("ln_typ") == "GLN":
        return ln.get("hj")
    if ln.get("ln_typ") in ("KLN", S.LN_TYP_MDL):
        return _sl_key_to_hj(ln.get("sl_zuordnung"))
    return None


def _students_active_in_hj(students: list[dict], hj: str) -> list[dict]:
    return [s for s in students if berechnung.student_active_in_hj(s, hj)]


def _rot_schwelle(data: dict | None) -> int:
    """Return the note_15 threshold below which a note is shown in red.

    Notes < threshold are considered failing:
      - Klasse 11+ and every Kurs (Oberstufe): threshold = 5 (notes 00–04 are red)
      - Otherwise:  threshold = 4 (notes 00–03 are red)
    """
    if not data:
        return 4
    if data.get("modus") == "kurs":
        return 5
    klasse = data.get("klasse")
    if klasse:
        digits = "".join(c for c in klasse if c.isdigit())
        if digits:
            try:
                if int(digits[:2]) >= 11:
                    return 5
            except ValueError:
                pass
    return 4


def _require_gradebook():
    data = _get_gradebook()
    if data is None:
        flash("Keine Datei geladen. Bitte zuerst eine Excel-Datei hochladen.", "warning")
        abort(redirect(url_for("grades.upload")))
    return data


# ── Index ─────────────────────────────────────────────────────────────────────

@grades_bp.route("/")
@login_required
def index():
    data = _get_gradebook()
    return render_template("grades/index.html", has_data=data is not None,
                           data=data)


@grades_bp.route("/demo-beispielklasse")
@login_required
def demo_beispielklasse():
    source_data, source_name, load_error = _load_demo_source_data()
    if source_data is None:
        flash(load_error or "Beispieldatei konnte nicht geladen werden.", "danger")
        return redirect(url_for("grades.index"))

    if not source_data.get("stammdaten") and not source_data.get("leistungsnachweise"):
        flash("Die gewählte Demo-Quelle ist leer. Bitte eine Notendatei mit Daten bereitstellen.", "danger")
        return redirect(url_for("grades.index"))

    _add_gradebook(source_data)
    flash(f"Beispielklasse geladen (Quelle: {source_name}).", "success")
    return redirect(url_for("grades.index"))


# ── Upload ────────────────────────────────────────────────────────────────────

def _load_zip_gradebooks(file_bytes: bytes, password: str | None) -> list[dict]:
    """Read every .xlsx entry in a Zip archive as a separate class."""
    try:
        with zipfile.ZipFile(io.BytesIO(file_bytes)) as zf:
            names = sorted(
                n for n in zf.namelist()
                if n.lower().endswith(".xlsx") and "__MACOSX" not in n
            )
            if not names:
                raise ExcelReadError("Im Zip-Archiv wurde keine .xlsx-Datei gefunden.")
            books = []
            for name in names:
                entry_bytes = zf.read(name)
                try:
                    books.append(load_gradebook(entry_bytes, password))
                except ExcelReadError as e:
                    raise ExcelReadError(f"Datei '{name}' im Zip-Archiv: {e}") from e
            return books
    except zipfile.BadZipFile as e:
        raise ExcelReadError(f"Ungültiges Zip-Format: {e}") from e


@grades_bp.route("/upload", methods=["GET", "POST"])
@login_required
def upload():
    form = UploadForm()
    if form.validate_on_submit():
        filename = (form.file.data.filename or "").lower()
        file_bytes = form.file.data.read()
        password = form.password.data or None
        try:
            if filename.endswith(".zip"):
                new_books = _load_zip_gradebooks(file_bytes, password)
                _replace_all_gradebooks(new_books)
                flash(f"{len(new_books)} Klasse(n) aus Zip-Datei geladen.", "success")
            else:
                data = load_gradebook(file_bytes, password)
                _add_gradebook(data)
                flash("Datei erfolgreich geladen.", "success")
            _set_source_password(password)
            return redirect(url_for("grades.index"))
        except ExcelReadError as e:
            flash(str(e), "danger")
    return render_template("grades/upload.html", form=form)


# ── Datei abgleichen (zwei Stände derselben Klasse zusammenführen) ────────────

_ABGLEICH_KEY = "_abgleich"   # importierte Klassen und ihr Ziel bis zur Bestätigung


def _abgleich_ziel_vorschlag(imp: dict, books: list[dict], vergeben: set) -> int | str:
    """Offene Klasse mit gleichem Namen (bevorzugt gleiches Schuljahr), sonst 'neu'."""
    key = abgleich.klassen_schluessel(imp)
    treffer = [i for i, b in enumerate(books) if abgleich.klassen_schluessel(b) == key and i not in vergeben]
    gleiches_sj = [i for i in treffer if books[i].get("schuljahr") == imp.get("schuljahr")]
    if gleiches_sj or treffer:
        return (gleiches_sj or treffer)[0]
    return "neu"


@grades_bp.route("/abgleich", methods=["GET", "POST"])
@login_required
def abgleich_upload():
    books = _get_gradebooks()
    if not books:
        flash("Zum Abgleichen zuerst den aktuellen Stand laden.", "warning")
        return redirect(url_for("grades.upload"))
    form = UploadForm()
    if form.validate_on_submit():
        filename = (form.file.data.filename or "").lower()
        file_bytes = form.file.data.read()
        password = form.password.data or session.get(_SOURCE_PW_KEY) or None
        try:
            if filename.endswith(".zip"):
                importiert = _load_zip_gradebooks(file_bytes, password)
            else:
                importiert = [load_gradebook(file_bytes, password)]
        except ExcelReadError as e:
            flash(str(e), "danger")
            return render_template("grades/abgleich_upload.html", form=form)
        vergeben: set = set()
        klassen = []
        for imp in importiert:
            imp.pop("_zugang", None)
            ziel = _abgleich_ziel_vorschlag(imp, books, vergeben)
            if isinstance(ziel, int):
                vergeben.add(ziel)
            klassen.append({"import": imp, "ziel": ziel})
        session[_ABGLEICH_KEY] = {"klassen": klassen, "datei": form.file.data.filename,
                                  "n_offen": len(books)}
        session.modified = True
        return redirect(url_for("grades.abgleich_pruefen"))
    return render_template("grades/abgleich_upload.html", form=form)


def _abgleich_stand() -> dict | None:
    stand = session.get(_ABGLEICH_KEY)
    # Wurden inzwischen Klassen geöffnet/geschlossen, passen die Ziel-Indizes nicht mehr
    if not stand or stand.get("n_offen") != len(_get_gradebooks()):
        session.pop(_ABGLEICH_KEY, None)
        return None
    return stand


@grades_bp.route("/abgleich/pruefen", methods=["GET", "POST"])
@login_required
def abgleich_pruefen():
    stand = _abgleich_stand()
    if stand is None:
        flash("Bitte die Datei zum Abgleichen (erneut) hochladen.", "warning")
        return redirect(url_for("grades.abgleich_upload"))
    books = _get_gradebooks()

    if request.method == "POST":
        aktion = request.form.get("aktion")
        if aktion == "verwerfen":
            session.pop(_ABGLEICH_KEY, None)
            flash("Abgleich verworfen – nichts geändert.", "info")
            return redirect(url_for("grades.index"))
        if aktion == "ziel":
            # Zuordnung der importierten Klassen ändern und neu vergleichen
            for c, k in enumerate(stand["klassen"]):
                wert = request.form.get(f"ziel_{c}", "")
                k["ziel"] = int(wert) if wert.isdigit() and int(wert) < len(books) else (
                    wert if wert in ("neu", "ignorieren") else k["ziel"])
            ziele = [k["ziel"] for k in stand["klassen"] if isinstance(k["ziel"], int)]
            if len(ziele) != len(set(ziele)):
                flash("Eine offene Klasse kann nur mit einer importierten Klasse abgeglichen werden.", "warning")
            session[_ABGLEICH_KEY] = stand
            session.modified = True
            return redirect(url_for("grades.abgleich_pruefen"))

        # Übernehmen
        ziele = [k["ziel"] for k in stand["klassen"] if isinstance(k["ziel"], int)]
        if len(ziele) != len(set(ziele)):
            flash("Eine offene Klasse kann nur mit einer importierten Klasse abgeglichen werden.", "danger")
            return redirect(url_for("grades.abgleich_pruefen"))
        meldungen = []
        for c, k in enumerate(stand["klassen"]):
            imp, ziel = k["import"], k["ziel"]
            if ziel == "ignorieren":
                continue
            if ziel == "neu":
                _sort_stammdaten(imp)
                books.append(imp)
                meldungen.append(f"{imp.get('klasse') or 'Klasse'}: als neue Klasse hinzugefügt")
                continue
            wahl = {}
            for key, wert in request.form.items():
                if key.startswith(f"w_{c}_") and wert in ("alt", "neu"):
                    eid = request.form.get("id_" + key[2:])
                    if eid:
                        wahl[eid] = wert
            neu_daten, zaehler = abgleich.anwenden(books[ziel], imp, wahl)
            _sort_stammdaten(neu_daten)
            books[ziel] = neu_daten
            meldungen.append(
                f"{neu_daten.get('klasse') or 'Klasse'}: {zaehler['auto']} ergänzt, "
                f"{zaehler['neu']} aus der importierten Datei, {zaehler['alt']} aus dem aktuellen Stand"
            )
        session[GRADEBOOKS_KEY] = books
        session.pop(_ABGLEICH_KEY, None)
        session.modified = True
        flash("Abgleich übernommen – " + "; ".join(meldungen) + ". Bitte danach exportieren.", "success")
        return redirect(url_for("grades.index"))

    klassen = []
    for c, k in enumerate(stand["klassen"]):
        imp, ziel = k["import"], k["ziel"]
        eintrag = {"c": c, "import": imp, "ziel": ziel, "auto": [], "konflikte": [], "n_konflikte": 0}
        if isinstance(ziel, int) and ziel < len(books):
            ergebnis = abgleich.vergleiche(books[ziel], imp)
            eintrag["auto"] = abgleich.gruppiert(ergebnis["auto"])
            eintrag["n_auto"] = len(ergebnis["auto"])
            # laufende Nummer je Konflikt für die Formularfelder
            for n, e in enumerate(ergebnis["konflikte"]):
                e["n"] = n
            eintrag["konflikte"] = abgleich.gruppiert(ergebnis["konflikte"])
            eintrag["n_konflikte"] = len(ergebnis["konflikte"])
        klassen.append(eintrag)
    return render_template("grades/abgleich.html", klassen=klassen, books=books, datei=stand.get("datei", ""))


# ── Legacy-Import (Admin only) ────────────────────────────────────────────────

_LEGACY_FILE_KEY   = "_legacy_bytes"
_LEGACY_PW_KEY     = "_legacy_pw"
_LEGACY_PROBE_KEY  = "_legacy_probe"
_SL_CHOICES        = ["SL1", "SL2", "SL3", "SL4"]
_HJ_CHOICES        = ["HJ1", "HJ2", "HJ3", "HJ4"]


def _admin_required():
    if not current_user.is_authenticated or not current_user.is_admin:
        abort(403)


@grades_bp.route("/legacy-import", methods=["GET", "POST"])
@login_required
def legacy_import():
    _admin_required()
    form = UploadForm()
    if form.validate_on_submit():
        file_bytes = form.file.data.read()
        password = form.password.data or None
        try:
            probe = probe_legacy_file(file_bytes, password)
        except Exception as e:
            flash(f"Datei konnte nicht gelesen werden: {e}", "danger")
            return render_template("grades/legacy_upload.html", form=form)
        if not probe["students"]:
            flash("Keine Schüler in der Datei gefunden.", "danger")
            return render_template("grades/legacy_upload.html", form=form)
        session[_LEGACY_FILE_KEY]  = file_bytes
        session[_LEGACY_PW_KEY]    = password
        session[_LEGACY_PROBE_KEY] = probe
        session.modified = True
        return redirect(url_for("grades.legacy_wizard"))
    return render_template("grades/legacy_upload.html", form=form)


@grades_bp.route("/legacy-import/wizard", methods=["GET", "POST"])
@login_required
def legacy_wizard():
    _admin_required()
    probe = session.get(_LEGACY_PROBE_KEY)
    if not probe:
        flash("Keine Datei zum Importieren gefunden. Bitte neu hochladen.", "warning")
        return redirect(url_for("grades.legacy_import"))

    if request.method == "POST":
        file_bytes = session.get(_LEGACY_FILE_KEY)
        password   = session.get(_LEGACY_PW_KEY)

        # ── Oberstufen-Kurs import (auto-assigned slots, no KLN/SL) ──────────
        if probe.get("is_oberstufe"):
            gln_sheets_selected = [
                gname for gname in probe.get("gln_sheets", [])
                if request.form.get(f"gln_{gname}")
            ]
            try:
                schuljahr, schuljahr_bis = _normalize_schuljahr_from_start(
                    request.form.get("schuljahr", ""),
                    "kurs",
                )
            except ValueError as e:
                flash(str(e), "danger")
                return render_template("grades/legacy_wizard.html", probe=probe,
                                       sl_choices=_SL_CHOICES, hj_choices=_HJ_CHOICES)
            selections = {
                "is_oberstufe":       True,
                "klasse":             request.form.get("klasse", "").strip(),
                "fach":               request.form.get("fach", "").strip(),
                "schuljahr":          schuljahr,
                "schuljahr_bis":      schuljahr_bis,
                "gln_sheets_selected": gln_sheets_selected,
                "gln_auto_slots":     probe.get("gln_auto_slots", {}),
            }
            try:
                data = import_legacy_file(file_bytes, password, selections)
            except Exception as e:
                flash(f"Import fehlgeschlagen: {e}", "danger")
                return render_template("grades/legacy_wizard.html", probe=probe,
                                       sl_choices=_SL_CHOICES, hj_choices=_HJ_CHOICES)
            _add_gradebook(data)
            for k in (_LEGACY_FILE_KEY, _LEGACY_PW_KEY, _LEGACY_PROBE_KEY):
                session.pop(k, None)
            session.modified = True
            n_lns = len(data["leistungsnachweise"])
            n_s   = len(data["stammdaten"])
            flash(f"Oberstufen-Import erfolgreich: {n_s} Schüler, {n_lns} Leistungsnachweise.", "success")
            return redirect(url_for("grades.index"))

        # ── collect KLN selections ────────────────────────────────────────
        kln_imports = []
        for sheet_info in probe.get("kln_sheets", []):
            sname = sheet_info["sheet"]
            for hue in sheet_info["hue_list"]:
                key = f"kln_{sname}_{hue['col']}"
                if request.form.get(key):
                    hj = request.form.get(f"kln_hj_{sname}_{hue['col']}", "HJ1")
                    sl = request.form.get(f"kln_sl_{sname}_{hue['col']}", "SL1")
                    kln_imports.append({
                        "sheet":   sname,
                        "col":     hue["col"],
                        "name":    hue["name"],
                        "max_pts": hue["max_pts"],
                        "hj":      hj if hj in _HJ_CHOICES else "HJ1",
                        "sl":      sl if sl in _SL_CHOICES else "SL1",
                    })

        # ── collect GLN selections ────────────────────────────────────────
        gln_imports = []
        for gname in probe.get("gln_sheets", []):
            if request.form.get(f"gln_{gname}"):
                hj = request.form.get(f"gln_hj_{gname}", "HJ1")
                gln_imports.append({
                    "sheet": gname,
                    "hj":    hj if hj in _HJ_CHOICES else "HJ1",
                    "sl":    None,
                })

        try:
            schuljahr, _ = _normalize_schuljahr_from_start(
                request.form.get("schuljahr", ""),
                "klasse",
            )
        except ValueError as e:
            flash(str(e), "danger")
            return render_template("grades/legacy_wizard.html", probe=probe,
                                   sl_choices=_SL_CHOICES, hj_choices=_HJ_CHOICES)

        selections = {
            "klasse":         request.form.get("klasse", "").strip(),
            "fach":           request.form.get("fach", "").strip(),
            "schuljahr":      schuljahr,
            "kln_imports":    kln_imports,
            "gln_imports":    gln_imports,
            "bis_sl":         request.form.get("bis_sl", "SL4"),
        }

        try:
            data = import_legacy_file(file_bytes, password, selections)
        except Exception as e:
            flash(f"Import fehlgeschlagen: {e}", "danger")
            return render_template("grades/legacy_wizard.html", probe=probe,
                                   sl_choices=_SL_CHOICES, hj_choices=_HJ_CHOICES)

        _add_gradebook(data)
        # Clean up temp session keys
        for k in (_LEGACY_FILE_KEY, _LEGACY_PW_KEY, _LEGACY_PROBE_KEY):
            session.pop(k, None)
        session.modified = True

        n_lns = len(data["leistungsnachweise"])
        n_s   = len(data["stammdaten"])
        flash(f"Import erfolgreich: {n_s} Schüler, {n_lns} Leistungsnachweise.", "success")
        return redirect(url_for("grades.index"))

    return render_template("grades/legacy_wizard.html", probe=probe,
                           sl_choices=_SL_CHOICES, hj_choices=_HJ_CHOICES)


# ── Notendatei-Import (freigeschaltete Nutzer) ────────────────────────────────

def _notendatei_allowed() -> bool:
    return current_user.is_authenticated and (
        current_user.is_admin or getattr(current_user, "notendatei_import", False)
    )


@grades_bp.route("/notendatei-import", methods=["GET", "POST"])
@login_required
def notendatei_import():
    if not _notendatei_allowed():
        abort(403)

    form = NotendateiImportForm()
    data = _get_gradebook()

    if form.validate_on_submit():
        file_bytes = form.file.data.read()
        password   = form.password.data or None

        # Validate it looks like a Notendatei
        if not is_notendatei(file_bytes, password):
            flash("Die Datei sieht nicht wie eine Notendatei aus (fehlendes 'Kurs' in A3 oder 'maximale Punkte' in Zeile 12).", "danger")
            return render_template("grades/notendatei_import.html", form=form, has_data=data is not None)

        try:
            result = read_notendatei(file_bytes, password)
        except Exception as e:
            flash(f"Datei konnte nicht gelesen werden: {e}", "danger")
            return render_template("grades/notendatei_import.html", form=form, has_data=data is not None)

        if not result["schueler"]:
            flash("Keine Schüler in der Datei gefunden.", "danger")
            return render_template("grades/notendatei_import.html", form=form, has_data=data is not None)

        # Determine LN name: user override > thema from file > fallback
        ln_name = form.name.data.strip() if form.name.data and form.name.data.strip() else (result["thema"] or "Notendatei-Import")
        ln_typ  = form.ln_typ.data or "GLN"
        hj      = form.hj.data if ln_typ == "GLN" else None
        sl      = form.sl_zuordnung.data if ln_typ in ("KLN", "GLN") else None
        gln_slot = form.gln_slot.data if ln_typ == "GLN" else None

        # Build unique sheet_name
        safe = ln_name.replace(" ", "_").replace("/", "_")[:20]
        sheet_name = f"LN_{safe}"

        new_ln = {
            "sheet_name":      sheet_name,
            "name":            ln_name,
            "ln_typ":          ln_typ,
            "hj":              hj,
            "sl_zuordnung":    sl,
            "gln_slot":        gln_slot,
            "nachtermin_von":  None,
            "noten_runden":    True,
            "thema":           result["thema"],
            "datum":           result["datum"],
            "aufgaben":        result["aufgaben"],
            "aufgaben_tree":   result["aufgaben_tree"],
            "schueler":        result["schueler"],
        }

        if data is None:
            # No gradebook open: create minimal one using class from the file
            data = {
                "klasse":             result.get("klasse", ""),
                "fach":               "",
                "schuljahr":          "",
                "modus":              "klasse",
                "stammdaten":         [],
                "leistungsnachweise": [],
                "mdl_noten":          {},
                "sl_noten_actual":    {},
                "hj_noten":           {},
                "schuljahr_noten_actual": {},
                "uebersicht_hj1":     None,
                "uebersicht_hj2":     None,
                "uebersicht_jahr":    None,
                "sl_gewichtung":      None,
            }
        else:
            # Auto-fill Klasse if still empty
            if not data.get("klasse") and result.get("klasse"):
                data["klasse"] = result["klasse"]

        # Match students to existing stammdaten (by Nachname, Vorname)
        existing_names = {
            f"{s['nachname']}, {s['vorname']}".strip(", ")
            for s in data.get("stammdaten", [])
        }
        new_stammdaten = []
        for s in new_ln["schueler"]:
            name = s["name"]
            if name not in existing_names:
                parts = name.split(",", 1)
                nn = parts[0].strip()
                vn = parts[1].strip() if len(parts) > 1 else ""
                new_stammdaten.append({
                    "nachname": nn, "vorname": vn,
                    "notizen": "", "status": S.SD_STATUS_AKTIV, "austritt": ""
                })
                existing_names.add(name)
        if new_stammdaten:
            data.setdefault("stammdaten", []).extend(new_stammdaten)

        data.setdefault("leistungsnachweise", []).append(new_ln)
        _save_gradebook(data)

        flash(f"Notendatei importiert: '{ln_name}' mit {len(new_ln['schueler'])} Schülern.", "success")
        # Find idx of new LN
        new_idx = len(data["leistungsnachweise"]) - 1
        return redirect(url_for("grades.ln_detail", ln_idx=new_idx))

    return render_template("grades/notendatei_import.html", form=form, has_data=data is not None)


@grades_bp.route("/close")
@login_required
def close_file():
    _close_all_gradebooks()
    _clear_source_password()
    flash("Alle Klassen geschlossen. Alle Daten wurden aus dem Speicher entfernt.", "info")
    return redirect(url_for("grades.index"))


@grades_bp.route("/switch-class/<int:idx>")
@login_required
def switch_class(idx):
    _set_active_index(idx)
    return redirect(url_for("grades.index"))


# ── Neue leere Datei erstellen ────────────────────────────────────────────────

@grades_bp.route("/new")
@login_required
def new_file():
    modus = request.args.get("modus", "klasse")
    if modus not in ("klasse", "kurs"):
        modus = "klasse"
    empty = {
        "modus": modus,
        "klasse": "",
        "fach": "",
        "schuljahr": schuljahr_from_date(),
        "stammdaten": [],
        "leistungsnachweise": [],
        "uebersicht_hj1": None,
        "uebersicht_hj2": None,
        "uebersicht_jahr": None,
    }
    if modus == "kurs":
        empty["kurs_typ"] = "GK"
        empty["kurs_stunden"] = 4
        empty["kurs_gewichtung"] = {"hj_gln_pct": 70.0, "hj_mdl_pct": 30.0}
        empty["mdl_noten_kurs"] = {}
        empty["hj_noten"] = {}
        label = "Neuer Kurs (Oberstufe) erstellt."
    else:
        label = "Neue leere Datei erstellt."
    _add_gradebook(empty)
    flash(label, "success")
    return redirect(url_for("grades.index"))


# ── Neue Datei per Wizard erstellen ─────────────────────────────────────────

_WIZARD_SD_FILE   = "_wizard_sd_bytes"
_WIZARD_SD_PW     = "_wizard_sd_pw"
_WIZARD_SD_DATA   = "_wizard_sd_data"
_WIZARD_LN_FILE   = "_wizard_ln_bytes"
_WIZARD_LN_PW     = "_wizard_ln_pw"
_WIZARD_LN_DATA   = "_wizard_ln_data"
_WIZARD_LN_MODUS  = "_wizard_ln_modus"
_WIZARD_KORN_DATA = "_wizard_korn_data"
# One-shot probes tied to a single wizard run; cleared on every fresh GET/submit.
_WIZARD_ONE_SHOT_KEYS = (
    _WIZARD_SD_FILE, _WIZARD_SD_PW, _WIZARD_SD_DATA,
    _WIZARD_LN_FILE, _WIZARD_LN_PW, _WIZARD_LN_DATA, _WIZARD_LN_MODUS,
)
# Korn2 data is intentionally kept across wizard runs so a second class can be
# picked from the same import without re-uploading the file.
_WIZARD_KEYS = _WIZARD_ONE_SHOT_KEYS + (_WIZARD_KORN_DATA,)


def _korn_grade(klasse: str) -> int | None:
    """Return the leading grade number from a Korn2 class label."""
    match = re.match(r"\s*(\d+)", klasse or "")
    return int(match.group(1)) if match else None


def _korn_grade_limits(modus: str) -> set[int]:
    cutoff = date(2027, 8, 1)
    if modus == "kurs":
        return {12, 13} if date.today() >= cutoff else {11, 12}
    return set(range(5, 12 if date.today() >= cutoff else 11))


def _korn_group_key(student: dict, modus: str) -> str | None:
    grade = _korn_grade(student.get("klasse", ""))
    if grade not in _korn_grade_limits(modus):
        return None
    return str(grade) if modus == "kurs" else student["klasse"]


def _korn_classes_summary(students: list[dict], modus: str = "klasse") -> list[dict]:
    """Group Korn2 students according to the selected wizard mode and date."""
    by_klasse: dict[str, int] = {}
    for student in students:
        group_key = _korn_group_key(student, modus)
        if group_key is not None:
            by_klasse[group_key] = by_klasse.get(group_key, 0) + 1
    classes = [{"klasse": k, "count": n} for k, n in by_klasse.items()]
    classes.sort(key=lambda c: korn_class_sort_key(c["klasse"]))
    return classes


def _wizard_filter_lns(lns: list[dict]) -> list[dict]:
    """Strip KLN/MDL and student grade data from LNs for wizard import."""
    filtered = []
    for ln in lns:
        if ln.get("ln_typ") in ("KLN", S.LN_TYP_MDL):
            continue
        ln_clean = {k: v for k, v in ln.items() if k != "schueler"}
        ln_clean["schueler"] = []
        filtered.append(ln_clean)
    return filtered


def _schuljahr_start_input(value: str | None) -> str:
    value = (value or "").strip()
    if len(value) == 4 and value.isdigit():
        return value[:2]
    return value


def _expand_schuljahr_span(start_two_digits: int, span_years: int) -> str:
    return f"{start_two_digits:02d}{(start_two_digits + span_years) % 100:02d}"


def _normalize_schuljahr_from_start(raw: str | None, modus: str) -> tuple[str, str]:
    raw = (raw or "").strip()
    if not raw:
        basis = schuljahr_from_date()
        start = int(basis[:2]) if len(basis) == 4 and basis.isdigit() else 0
    elif raw.isdigit() and len(raw) == 2:
        start = int(raw)
    elif raw.isdigit() and len(raw) == 4:
        start = int(raw[-2:])
    else:
        raise ValueError("Bitte das Start-Schuljahr als 2 oder 4 Ziffern angeben, z.B. 25 oder 2025.")

    schuljahr = _expand_schuljahr_span(start, 1)
    schuljahr_bis = _expand_schuljahr_span(start + 1, 1) if modus == "kurs" else ""
    return schuljahr, schuljahr_bis


@grades_bp.route("/new-wizard", methods=["GET", "POST"])
@login_required
def new_wizard():
    if request.method == "GET":
        modus = request.args.get("modus", "klasse")
        if modus not in ("klasse", "kurs"):
            modus = "klasse"
        for k in _WIZARD_ONE_SHOT_KEYS:
            session.pop(k, None)
        session.modified = True
        korn_data = session.get(_WIZARD_KORN_DATA)
        korn_classes = _korn_classes_summary(korn_data, modus) if korn_data else []
        return render_template(
            "grades/new_wizard.html",
            modus=modus,
            schuljahr=_schuljahr_start_input(schuljahr_from_date()),
            korn_classes=korn_classes,
        )

    # POST: final submit
    modus = request.form.get("modus", "klasse")
    if modus not in ("klasse", "kurs"):
        modus = "klasse"

    try:
        schuljahr, schuljahr_bis = _normalize_schuljahr_from_start(
            request.form.get("schuljahr", ""),
            modus,
        )
    except ValueError as e:
        flash(str(e), "danger")
        return render_template(
            "grades/new_wizard.html",
            modus=modus,
            schuljahr=request.form.get("schuljahr", "").strip() or _schuljahr_start_input(schuljahr_from_date()),
        )

    empty = {
        "modus":              modus,
        "klasse":             request.form.get("klasse", "").strip(),
        "fach":               request.form.get("fach", "").strip(),
        "schuljahr":          schuljahr,
        "stammdaten":         [],
        "leistungsnachweise": [],
        "uebersicht_hj1":     None,
        "uebersicht_hj2":     None,
        "uebersicht_jahr":    None,
    }
    if modus == "kurs":
        kurs_typ = request.form.get("kurs_typ", "GK")
        empty["schuljahr_bis"] = schuljahr_bis
        empty["kurs_typ"] = kurs_typ if kurs_typ in ("GK", "LK") else "GK"
        try:
            empty["kurs_stunden"] = int(request.form.get("kurs_stunden", "4"))
        except (ValueError, TypeError):
            empty["kurs_stunden"] = 4
        if empty["kurs_typ"] == "LK":
            empty["kurs_stunden"] = 5
        empty["kurs_gewichtung"] = {"hj_gln_pct": 70.0, "hj_mdl_pct": 30.0}
        empty["mdl_noten_kurs"] = {}
        empty["hj_noten"] = {}

    # ── Schüler import ────────────────────────────────────────────────────
    if request.form.get("sd_imported") == "1":
        sd_data = session.get(_WIZARD_SD_DATA)
        if sd_data is not None:
            selection_present = request.form.get("sd_selection_present") == "1"
            if selection_present:
                selected_indices = set()
                for raw_idx in request.form.getlist("sd_selected"):
                    try:
                        idx = int(raw_idx)
                    except (ValueError, TypeError):
                        continue
                    if 0 <= idx < len(sd_data):
                        selected_indices.add(idx)
                empty["stammdaten"] = [
                    s for i, s in enumerate(sd_data)
                    if i in selected_indices
                ]
            else:
                # Backward-compatible fallback for older browser state.
                abgaenger_include = set(request.form.getlist("abgaenger_include"))
                stammdaten = []
                for s in sd_data:
                    if _student_is_currently_active(s):
                        stammdaten.append(s)
                    elif _student_is_ausgeschieden(s):
                        name_key = f"{s['nachname']}, {s['vorname']}"
                        if name_key in abgaenger_include:
                            stammdaten.append(s)
                empty["stammdaten"] = stammdaten

    # ── LN import ─────────────────────────────────────────────────────────
    if request.form.get("ln_imported") == "1":
        ln_data    = session.get(_WIZARD_LN_DATA)
        ln_modus   = session.get(_WIZARD_LN_MODUS, "klasse")
        if ln_data is not None:
            if ln_modus != modus:
                for k in _WIZARD_KEYS:
                    session.pop(k, None)
                session.modified = True
                src_label = "Kurs (Oberstufe)" if ln_modus == "kurs" else "Klasse"
                flash(
                    f"Die ausgewählte LN-Datei ist eine {src_label}-Datei und passt "
                    f"nicht zum gewählten Modus. Bitte erneut auswählen.",
                    "danger",
                )
                return redirect(url_for("grades.new_wizard", modus=modus))
            empty["leistungsnachweise"] = ln_data

    # ── Korn2 import (takes priority over the manual Schüler-Import) ──────
    if request.form.get("korn_imported") == "1":
        korn_data = session.get(_WIZARD_KORN_DATA)
        if korn_data is not None:
            selected_indices = set()
            for raw_idx in request.form.getlist("korn_selected"):
                try:
                    idx = int(raw_idx)
                except (ValueError, TypeError):
                    continue
                if 0 <= idx < len(korn_data):
                    selected_indices.add(idx)
            empty["stammdaten"] = [
                {
                    "nachname": korn_data[i]["nachname"],
                    "vorname":  korn_data[i]["vorname"],
                    "status":   S.SD_STATUS_AKTIV,
                    "austritt": "",
                }
                for i in sorted(selected_indices)
            ]

    for k in _WIZARD_ONE_SHOT_KEYS:
        session.pop(k, None)
    session.modified = True

    _add_gradebook(empty)

    n_sd = len(empty["stammdaten"])
    n_ln = len(empty["leistungsnachweise"])
    label = "Neuer Kurs erstellt." if modus == "kurs" else "Neue Klasse erstellt."
    extras = []
    if n_sd:
        extras.append(f"{n_sd} Schüler importiert.")
    if n_ln:
        extras.append(f"{n_ln} Leistungsnachweise importiert.")
    flash(label + (" " + " ".join(extras) if extras else ""), "success")
    return redirect(url_for("grades.index"))


@grades_bp.route("/new-wizard/probe-schueler", methods=["POST"])
@login_required
def wizard_probe_schueler():
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify(ok=False, error="Keine Datei ausgewählt.")
    file_bytes = f.read()
    password   = request.form.get("password") or None
    try:
        data = load_gradebook(file_bytes, password)
    except ExcelReadError as e:
        return jsonify(ok=False, error=str(e))
    except Exception as e:
        return jsonify(ok=False, error=f"Datei konnte nicht gelesen werden: {e}")

    stammdaten = data.get("stammdaten", [])
    aktive = []
    abgaenger = []
    for idx, s in enumerate(stammdaten):
        entry = {
            "idx": idx,
            "nachname": s["nachname"],
            "vorname": s["vorname"],
        }
        if _student_is_currently_active(s):
            aktive.append(entry)
        elif _student_is_ausgeschieden(s):
            abgaenger.append({
                **entry,
                "austritt": s.get("austritt", ""),
                "abgang_nach_hj": s.get("abgang_nach_hj") or "",
            })

    session[_WIZARD_SD_FILE] = file_bytes
    session[_WIZARD_SD_PW]   = password
    session[_WIZARD_SD_DATA] = stammdaten
    session.modified = True

    return jsonify(ok=True, aktive=aktive, abgaenger=abgaenger)


@grades_bp.route("/new-wizard/probe-ln", methods=["POST"])
@login_required
def wizard_probe_ln():
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify(ok=False, error="Keine Datei ausgewählt.")
    file_bytes   = f.read()
    password     = request.form.get("password") or None
    modus_target = request.form.get("modus_target", "klasse")
    if modus_target not in ("klasse", "kurs"):
        modus_target = "klasse"
    try:
        data = load_gradebook(file_bytes, password)
    except ExcelReadError as e:
        return jsonify(ok=False, error=str(e))
    except Exception as e:
        return jsonify(ok=False, error=f"Datei konnte nicht gelesen werden: {e}")

    modus_src    = data.get("modus", "klasse")
    mismatch     = modus_src != modus_target
    filtered_lns = _wizard_filter_lns(data.get("leistungsnachweise", []))

    ln_summary = []
    for ln in filtered_lns:
        max_punkte = sum((a.get("max_punkte") or 0) for a in ln.get("aufgaben", []))
        ln_summary.append({
            "name":       ln.get("name", ""),
            "ln_typ":     ln.get("ln_typ", ""),
            "hj":         ln.get("hj") or "–",
            "n_aufgaben": len(ln.get("aufgaben", [])),
            "max_punkte": round(max_punkte, 1),
        })

    vorschlag = {
        "klasse":        data.get("klasse", ""),
        "fach":          data.get("fach", ""),
        "schuljahr":     _schuljahr_start_input(data.get("schuljahr", "")),
        "kurs_typ":      data.get("kurs_typ", "GK"),
        "kurs_stunden":  data.get("kurs_stunden", 4),
    }

    session[_WIZARD_LN_FILE]  = file_bytes
    session[_WIZARD_LN_PW]    = password
    session[_WIZARD_LN_DATA]  = filtered_lns
    session[_WIZARD_LN_MODUS] = modus_src
    session.modified = True

    return jsonify(
        ok=True,
        lns=ln_summary,
        modus_src=modus_src,
        mismatch=mismatch,
        vorschlag=vorschlag,
    )


@grades_bp.route("/new-wizard/probe-korn", methods=["POST"])
@login_required
def wizard_probe_korn():
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify(ok=False, error="Keine Datei ausgewählt.")
    file_bytes = f.read()
    password   = request.form.get("password") or None
    modus = request.form.get("modus", "klasse")
    if modus not in ("klasse", "kurs"):
        modus = "klasse"
    try:
        students = parse_korn_csv(file_bytes, password)
    except ExcelReadError as e:
        return jsonify(ok=False, error=str(e))
    except Exception as e:
        return jsonify(ok=False, error=f"Datei konnte nicht gelesen werden: {e}")

    session[_WIZARD_KORN_DATA] = students
    session.modified = True

    return jsonify(ok=True, classes=_korn_classes_summary(students, modus))


@grades_bp.route("/new-wizard/korn-clear", methods=["POST"])
@login_required
def wizard_korn_clear():
    session.pop(_WIZARD_KORN_DATA, None)
    session.modified = True
    return jsonify(ok=True)


@grades_bp.route("/new-wizard/korn-students", methods=["POST"])
@login_required
def wizard_korn_students():
    korn_data = session.get(_WIZARD_KORN_DATA)
    if korn_data is None:
        return jsonify(ok=False, error="Keine Korn-Daten im Speicher. Bitte Datei erneut analysieren.")
    klasse = request.form.get("klasse", "")
    modus = request.form.get("modus", "klasse")
    if modus not in ("klasse", "kurs"):
        modus = "klasse"
    students = [
        {"idx": idx, "nachname": s["nachname"], "vorname": s["vorname"]}
        for idx, s in enumerate(korn_data)
        if _korn_group_key(s, modus) == klasse
    ]
    return jsonify(ok=True, klasse=klasse, students=students)


@grades_bp.route("/klasse", methods=["POST"])
@login_required
def set_klasse():
    data = _require_gradebook()
    data["klasse"] = request.form.get("klasse", "").strip()
    _save_gradebook(data)
    flash("Klassenbezeichnung gespeichert.", "success")
    return redirect(url_for("grades.index"))


# ── Stammdaten ────────────────────────────────────────────────────────────────

def _parse_name(raw: str) -> tuple[str, str] | None:
    """Parse a single name string into (nachname, vorname).
    Accepts 'Nachname, Vorname' or 'Vorname Nachname' forms.
    Returns None if the string is empty or looks like a header."""
    raw = raw.strip()
    if not raw:
        return None
    if "," in raw:
        parts = [p.strip() for p in raw.split(",", 1)]
        return (parts[0], parts[1]) if parts[0] else None
    parts = raw.split()
    if len(parts) >= 2:
        return (parts[-1], " ".join(parts[:-1]))
    return (raw, "")


def _import_students_from_wb(wb) -> tuple[list[dict], str | None]:
    """Parse first sheet of an openpyxl workbook.
    Returns (students_list, error_message_or_None)."""
    import re
    ws = wb.worksheets[0]
    rows = list(ws.iter_rows(values_only=True))
    if not rows:
        return [], "Die Tabelle ist leer."

    # ── Try to find header row with known column names ──────────────────────
    NACHNAME_KEYS = {"nachname", "name", "familienname", "last name", "lastname"}
    VORNAME_KEYS  = {"vorname", "first name", "firstname", "given name"}
    FULLNAME_KEYS = {"name", "schüler", "schueler", "vollständiger name", "full name"}

    col_nachname = col_vorname = col_fullname = None
    header_row_idx = None

    for row_idx, row in enumerate(rows[:10]):  # search in first 10 rows
        cells = [str(c).strip().lower() if c is not None else "" for c in row]
        for col_idx, cell in enumerate(cells):
            if cell in NACHNAME_KEYS:
                col_nachname = col_idx
            elif cell in VORNAME_KEYS:
                col_vorname = col_idx
            elif cell in FULLNAME_KEYS and col_nachname is None and col_vorname is None:
                col_fullname = col_idx
        if col_nachname is not None or col_vorname is not None or col_fullname is not None:
            header_row_idx = row_idx
            break

    students = []

    if header_row_idx is not None:
        data_rows = rows[header_row_idx + 1:]
        for row in data_rows:
            if not any(row):
                continue
            if col_nachname is not None and col_vorname is not None:
                nn = str(row[col_nachname]).strip() if col_nachname < len(row) and row[col_nachname] else ""
                vn = str(row[col_vorname]).strip()  if col_vorname  < len(row) and row[col_vorname]  else ""
                if nn:
                    students.append({"nachname": nn, "vorname": vn,
                                     "status": S.SD_STATUS_AKTIV, "austritt": ""})
            elif col_nachname is not None:
                nn = str(row[col_nachname]).strip() if col_nachname < len(row) and row[col_nachname] else ""
                if nn:
                    students.append({"nachname": nn, "vorname": "",
                                     "status": S.SD_STATUS_AKTIV, "austritt": ""})
            elif col_vorname is not None:
                vn = str(row[col_vorname]).strip() if col_vorname < len(row) and row[col_vorname] else ""
                if vn:
                    students.append({"nachname": "", "vorname": vn,
                                     "status": S.SD_STATUS_AKTIV, "austritt": ""})
            else:  # fullname column
                raw = str(row[col_fullname]).strip() if col_fullname < len(row) and row[col_fullname] else ""
                parsed = _parse_name(raw)
                if parsed:
                    students.append({"nachname": parsed[0], "vorname": parsed[1],
                                     "status": S.SD_STATUS_AKTIV, "austritt": ""})
        if not students:
            return [], "Spalten gefunden, aber keine Schülerdaten darunter."
        return students, None

    # ── No header found: try first column as "Nachname, Vorname" ────────────
    for row in rows:
        if not any(row):
            continue
        raw = str(row[0]).strip() if row[0] is not None else ""
        parsed = _parse_name(raw)
        if parsed:
            students.append({"nachname": parsed[0], "vorname": parsed[1],
                             "status": S.SD_STATUS_AKTIV, "austritt": ""})

    if students:
        return students, None

    return [], (
        "Keine erkennbaren Namensspalten gefunden. "
        "Erwartet werden Spaltenköpfe wie 'Nachname'/'Vorname' oder 'Name'."
    )


def _sort_stammdaten(data: dict) -> None:
    """Sort students alphabetically by Nachname then Vorname (case-insensitive)."""
    data["stammdaten"].sort(key=lambda s: (s.get("nachname", "").lower(), s.get("vorname", "").lower()))


def _sync_active_students_into_lns(data: dict) -> int:
    """Ensure all active students exist in matching LN rosters.

    Returns the number of new LN student rows that were created.
    """
    added_rows = 0
    modus = data.get("modus", "klasse")
    students = data.get("stammdaten", [])

    for ln in data.get("leistungsnachweise", []):
        # Nachtermin rosters are intentionally managed separately.
        if ln.get("nachtermin_von"):
            continue

        ln_type = ln.get("ln_typ")
        ln_target_hj = _ln_target_hj(ln)
        n_tasks = len(ln.get("aufgaben", []))
        roster = ln.setdefault("schueler", [])
        existing = {s.get("name", "").strip() for s in roster}

        for s in students:
            if ln_target_hj:
                if not berechnung.student_active_in_hj(s, ln_target_hj):
                    continue
            elif not _student_is_currently_active(s):
                continue

            full_name = f"{s['nachname']}, {s['vorname']}".strip(", ")
            if full_name in existing:
                continue

            entry = {
                "name": full_name,
                "punkte": [None] * n_tasks,
                "note_15": None,
                "note_6": None,
            }
            if ln_type == S.LN_TYP_ABT:
                entry["kuerzel"] = ""
                entry["abt_grenzfall_bestaetigt"] = False
                entry["ignoriert"] = False
            else:
                entry["ignoriert"] = False

            roster.append(entry)
            existing.add(full_name)
            added_rows += 1

        _sort_ln_roster(ln)

    return added_rows


def _roster_sort_key(row: dict) -> tuple[str, str]:
    """Sort key matching _sort_stammdaten for a roster name "Nachname, Vorname"."""
    nachname, _, vorname = (row.get("name") or "").partition(",")
    return (nachname.strip().lower(), vorname.strip().lower())


def _sort_ln_roster(ln: dict) -> bool:
    """Sort the roster of *ln* alphabetically (like the Stammdaten). Returns True if the order changed."""
    roster = ln.get("schueler") or []
    sortiert = sorted(roster, key=_roster_sort_key)
    if [id(r) for r in sortiert] == [id(r) for r in roster]:
        return False
    roster[:] = sortiert
    return True


def _ln_student_row(ln: dict, full_name: str) -> dict:
    """Return an empty roster row for *full_name* in *ln*."""
    entry = {
        "name": full_name,
        "punkte": [None] * len(ln.get("aufgaben", [])),
        "note_15": None,
        "note_6": None,
        "ignoriert": False,
    }
    if ln.get("ln_typ") == S.LN_TYP_ABT:
        entry["kuerzel"] = ""
        entry["abt_grenzfall_bestaetigt"] = False
    return entry


def _ln_nachrueck_kandidaten(data: dict, ln: dict) -> list[dict]:
    """Students from the Stammdaten who are missing in the roster of *ln*.

    Each entry: {name, hinweis} – hinweis explains why the student was not added
    automatically (e.g. ausgeschieden, erst später aufgenommen), else "".
    """
    existing = {s.get("name", "").strip() for s in ln.get("schueler", [])}
    target_hj = _ln_target_hj(ln)
    result = []
    for s in data.get("stammdaten", []):
        full_name = f"{s.get('nachname', '')}, {s.get('vorname', '')}".strip(", ")
        if not full_name or full_name in existing:
            continue
        hinweis = ""
        if _student_is_ausgeschieden(s):
            hinweis = "ausgeschieden"
        elif target_hj and not berechnung.student_active_in_hj(s, target_hj):
            hinweis = f"erst ab {s.get('aufnahme_ab_hj')}"
        result.append({"name": full_name, "hinweis": hinweis})
    return result


@grades_bp.route("/stammdaten/import-excel", methods=["POST"])
@login_required
def stammdaten_import_excel():
    data = _require_gradebook()
    file = request.files.get("import_file")
    password = request.form.get("import_password") or None
    if not file or not file.filename.endswith(".xlsx"):
        flash("Bitte eine .xlsx-Datei auswählen.", "warning")
        return redirect(url_for("grades.stammdaten"))

    file_bytes = file.read()
    try:
        from app.excel.reader import _open_workbook, ExcelReadError
        wb = _open_workbook(file_bytes, password)
    except Exception as e:
        flash(f"Fehler beim Öffnen der Datei: {e}", "danger")
        return redirect(url_for("grades.stammdaten"))

    students, error = _import_students_from_wb(wb)
    if error:
        flash(f"Import fehlgeschlagen: {error}", "danger")
        return redirect(url_for("grades.stammdaten"))

    existing_names = {(s["nachname"], s["vorname"]) for s in data["stammdaten"]}
    added = 0
    for s in students:
        key = (s["nachname"], s["vorname"])
        if key not in existing_names:
            data["stammdaten"].append(s)
            existing_names.add(key)
            added += 1

    _sort_stammdaten(data)
    ln_rows_added = _sync_active_students_into_lns(data)
    _save_gradebook(data)
    msg = f"{added} Schüler importiert ({len(students) - added} bereits vorhanden)."
    if ln_rows_added:
        msg += f" {ln_rows_added} LN-Zeilen ergänzt."
    flash(msg, "success")
    return redirect(url_for("grades.stammdaten"))


@grades_bp.route("/stammdaten/import-paste", methods=["POST"])
@login_required
def stammdaten_import_paste():
    data = _require_gradebook()
    payload = request.get_json(force=True, silent=True)
    if not payload or "text" not in payload:
        return {"ok": False, "error": "Kein Text übermittelt."}, 400

    lines = payload["text"].strip().splitlines()
    existing_names = {(s["nachname"], s["vorname"]) for s in data["stammdaten"]}
    added = skipped = 0
    for line in lines:
        # Each line may be tab-separated (Excel copy) or plain
        parts = line.split("\t")
        raw = parts[0].strip()
        if not raw:
            continue
        # If two tab-separated columns, treat as Nachname \t Vorname
        if len(parts) >= 2 and parts[1].strip():
            nn, vn = raw, parts[1].strip()
        else:
            parsed = _parse_name(raw)
            if not parsed:
                continue
            nn, vn = parsed

        key = (nn, vn)
        if key not in existing_names:
            data["stammdaten"].append({"nachname": nn, "vorname": vn,
                                       "status": S.SD_STATUS_AKTIV, "austritt": ""})
            existing_names.add(key)
            added += 1
        else:
            skipped += 1

    _sort_stammdaten(data)
    _sync_active_students_into_lns(data)
    _save_gradebook(data)
    return {"ok": True, "added": added, "skipped": skipped}


@grades_bp.route("/stammdaten", methods=["GET", "POST"])
@login_required
def stammdaten():
    data = _require_gradebook()
    add_form = StammdatenForm()
    austritt_form = AustrittForm()
    aufnahme_form = AufnahmeForm()

    if add_form.validate_on_submit() and "add_student" in request.form:
        data["stammdaten"].append({
            "nachname": add_form.nachname.data,
            "vorname":  add_form.vorname.data,
            "status":   S.SD_STATUS_AKTIV,
            "austritt": "",
        })
        _sort_stammdaten(data)
        _sync_active_students_into_lns(data)
        _save_gradebook(data)
        flash("Schüler hinzugefügt.", "success")
        return redirect(url_for("grades.stammdaten"))

    return render_template(
        "grades/stammdaten.html",
        students=data["stammdaten"],
        add_form=add_form,
        austritt_form=austritt_form,
        aufnahme_form=aufnahme_form,
        modus=data.get("modus", "klasse"),
    )


@grades_bp.route("/stammdaten/austritt", methods=["POST"])
@login_required
def student_austritt():
    data = _require_gradebook()
    idx = request.form.get("student_index", type=int)
    abgang_hj = request.form.get("abgang_nach_hj", "HJ2")
    if idx is not None and 0 <= idx < len(data["stammdaten"]):
        data["stammdaten"][idx]["status"] = S.SD_STATUS_AUSGESCHIEDEN
        data["stammdaten"][idx]["abgang_nach_hj"] = abgang_hj
        _save_gradebook(data)
        flash("Schüler als ausgeschieden markiert.", "success")
    return redirect(url_for("grades.stammdaten"))


@grades_bp.route("/stammdaten/aufnahme", methods=["POST"])
@login_required
def student_aufnahme():
    data = _require_gradebook()
    idx = request.form.get("student_index", type=int)
    aufnahme_hj = request.form.get("aufnahme_ab_hj", "HJ2")
    if aufnahme_hj not in berechnung.HJ_ORDER[1:]:  # HJ2, HJ3, HJ4 only
        aufnahme_hj = "HJ2"
    if idx is not None and 0 <= idx < len(data["stammdaten"]):
        data["stammdaten"][idx]["aufnahme_ab_hj"] = aufnahme_hj
        _save_gradebook(data)
        flash("Schüler als zum Halbjahr aufgenommen markiert.", "success")
    return redirect(url_for("grades.stammdaten"))


@grades_bp.route("/stammdaten/aufnahme-entfernen/<int:idx>", methods=["POST"])
@login_required
def student_aufnahme_entfernen(idx):
    data = _require_gradebook()
    if 0 <= idx < len(data["stammdaten"]):
        data["stammdaten"][idx].pop("aufnahme_ab_hj", None)
        data["stammdaten"][idx].pop("aufnahme_vorherige_noten", None)
        _save_gradebook(data)
        flash("Aufnahme-Markierung entfernt.", "success")
    return redirect(url_for("grades.stammdaten"))


@grades_bp.route("/stammdaten/reaktivieren/<int:idx>", methods=["POST"])
@login_required
def student_reaktivieren(idx):
    data = _require_gradebook()
    if 0 <= idx < len(data["stammdaten"]):
        data["stammdaten"][idx]["status"] = S.SD_STATUS_AKTIV
        data["stammdaten"][idx]["austritt"] = ""
        _sync_active_students_into_lns(data)
        _save_gradebook(data)
        flash("Schüler reaktiviert.", "success")
    return redirect(url_for("grades.stammdaten"))


@grades_bp.route("/stammdaten/loeschen/<int:idx>", methods=["POST"])
@login_required
def student_loeschen(idx):
    data = _require_gradebook()
    if 0 <= idx < len(data["stammdaten"]):
        data["stammdaten"].pop(idx)
        _save_gradebook(data)
        flash("Schüler gelöscht.", "success")
    return redirect(url_for("grades.stammdaten"))


@grades_bp.route("/stammdaten/umbenennen/<int:idx>", methods=["POST"])
@login_required
def student_umbenennen(idx):
    data = _require_gradebook()
    if idx < 0 or idx >= len(data["stammdaten"]):
        abort(404)
    nachname = request.form.get("nachname", "").strip()
    vorname  = request.form.get("vorname", "").strip()
    if not nachname or not vorname:
        flash("Name und Vorname dürfen nicht leer sein.", "danger")
        return redirect(url_for("grades.stammdaten"))

    old_name = f"{data['stammdaten'][idx]['nachname']}, {data['stammdaten'][idx]['vorname']}"
    new_name = f"{nachname}, {vorname}"

    data["stammdaten"][idx]["nachname"] = nachname
    data["stammdaten"][idx]["vorname"]  = vorname

    # Rename all references to old_name → new_name in the gradebook
    if old_name != new_name:
        for ln in data.get("leistungsnachweise", []):
            for sc in ln.get("schueler", []):
                if sc.get("name") == old_name:
                    sc["name"] = new_name
        for store in ("mdl_noten", "sl_noten_actual", "hj_noten",
                      "verhalten_noten", "mitarbeit_noten",
                      "schuljahr_noten_actual", "mdl_noten_kurs",
                      "vorherige_noten"):
            d = data.get(store)
            if isinstance(d, dict) and old_name in d:
                d[new_name] = d.pop(old_name)

    _sort_stammdaten(data)
    _save_gradebook(data)
    flash(f"Name geändert: {old_name} → {new_name}", "success")
    return redirect(url_for("grades.stammdaten"))


@grades_bp.route("/api/aufnahme-vorherige-note-speichern", methods=["POST"])
@login_required
def aufnahme_vorherige_note_speichern():
    """Save (or clear) a previous-school HJ note for a mid-year enrolled student."""
    data = _require_gradebook()
    payload = request.get_json(force=True, silent=True)
    if not payload:
        return {"ok": False, "error": "Invalid payload"}, 400
    student_name = payload.get("name")
    hj = payload.get("hj")
    note = payload.get("note")
    if not student_name or not hj:
        return {"ok": False, "error": "name and hj required"}, 400
    if hj not in berechnung.HJ_ORDER:
        return {"ok": False, "error": "Invalid HJ"}, 400
    for s in data["stammdaten"]:
        name = f"{s['nachname']}, {s['vorname']}"
        if name == student_name:
            prev = s.setdefault("aufnahme_vorherige_noten", {})
            if note is None:
                prev.pop(hj, None)
            else:
                try:
                    prev[hj] = max(0, min(15, int(note)))
                except (ValueError, TypeError):
                    return {"ok": False, "error": "Invalid note value"}, 400
            _save_gradebook(data)
            return {"ok": True}
    return {"ok": False, "error": "Student not found"}, 404


# ── Leistungsnachweise ────────────────────────────────────────────────────────

@grades_bp.route("/ln")
@login_required
def ln_list():
    data = _require_gradebook()
    new_form = NewLNForm()
    # Preselect via ?typ=MDL&sl=SL2 (e.g. link "Mehrere mündliche Noten vergeben?")
    preset_typ = request.args.get("typ")
    if preset_typ in dict(new_form.ln_typ.choices):
        new_form.ln_typ.data = preset_typ
    if request.args.get("sl") in berechnung.SL_KEYS:
        new_form.sl_zuordnung.data = request.args.get("sl")
    lns = data["leistungsnachweise"]
    nt_count = {}
    for ln in lns:
        if ln.get("nachtermin_von"):
            nt_count[ln["nachtermin_von"]] = nt_count.get(ln["nachtermin_von"], 0) + 1
    return render_template("grades/ln_list.html", lns=lns, nt_count=nt_count,
                           new_form=new_form, open_new_modal=bool(preset_typ),
                           ln_meta=[{k: ln.get(k) for k in ("ln_typ", "hj", "sl_zuordnung", "gln_slot")}
                                    for ln in data["leistungsnachweise"] if not ln.get("nachtermin_von")],
                           modus=data.get("modus", "klasse"),
                           gln_slot_choices=GLN_SLOT_CHOICES)


@grades_bp.route("/ln/<int:ln_idx>/loeschen", methods=["POST"])
@login_required
def ln_loeschen(ln_idx):
    """Delete a Leistungsnachweis by index."""
    data = _require_gradebook()
    lns = data["leistungsnachweise"]
    if ln_idx < len(lns):
        ln = lns[ln_idx]
        if ln.get("nachtermin_von"):
            abort(400)  # Nachtermine are deleted on their own page
        data["leistungsnachweise"] = [x for x in lns
                                      if x is not ln and x.get("nachtermin_von") != ln["sheet_name"]]
        _save_gradebook(data)
        flash("Leistungsnachweis gelöscht.", "success")
    return redirect(url_for("grades.ln_list"))


@grades_bp.route("/ln/neu", methods=["POST"])
@login_required
def ln_neu():
    data = _require_gradebook()
    form = NewLNForm()
    if form.validate_on_submit():
        name = form.name.data.strip()
        ln_typ = form.ln_typ.data          # 'GLN', 'KLN', 'MDL' or 'ABT'
        modus = data.get("modus", "klasse")

        if ln_typ == S.LN_TYP_MDL and modus == "kurs":
            flash("Mündliche Teilnoten gibt es nur im Klassen-Modus.", "warning")
            return redirect(url_for("grades.ln_list"))
        if ln_typ == "ABT":
            gln_slot = None
            hj = None
            sl_zuordnung = None
        elif modus == "kurs" and ln_typ == "GLN":
            gln_slot = form.gln_slot.data
            hj = berechnung.gln_slot_to_hj(gln_slot)
            sl_zuordnung = None
        else:
            gln_slot = None
            hj = form.hj.data if ln_typ == "GLN" else None
            sl_zuordnung = form.sl_zuordnung.data if ln_typ in ("KLN", S.LN_TYP_MDL) else None

        taken = {ln["sheet_name"].lower() for ln in data["leistungsnachweise"]}
        if (S.LN_SHEET_PREFIX + name).lower() in taken:
            flash("Ein Leistungsnachweis mit diesem Namen existiert bereits.", "warning")
            return redirect(url_for("grades.ln_list"))
        sheet_name = S.safe_sheet_name(S.LN_SHEET_PREFIX + name, taken)  # Excel: ≤ 31 chars

        schueler = []
        ln_target_hj = _ln_target_hj({"ln_typ": ln_typ, "hj": hj, "sl_zuordnung": sl_zuordnung})
        for s in data["stammdaten"]:
            if ln_target_hj:
                if not berechnung.student_active_in_hj(s, ln_target_hj):
                    continue
            elif not _student_is_currently_active(s):
                continue
            schueler.append({
                "name": f"{s['nachname']}, {s['vorname']}",
                "punkte": [],
                "note_15": None,
                "note_6": None,
            })

        data["leistungsnachweise"].append({
            "sheet_name": sheet_name,
            "name": name,
            "ln_typ": ln_typ,
            "hj": hj,
            "gln_slot": gln_slot,
            "sl_zuordnung": sl_zuordnung,
            "nachtermin_von": None,
            "noten_runden": False if ln_typ in ("ABT", S.LN_TYP_MDL) else True,
            "thema": form.thema.data.strip() if form.thema.data else "",
            "datum": form.datum.data.strip() if form.datum.data else "",
            "aufgaben": [],
            "aufgaben_tree": [],
            "schueler": schueler,
        })
        _save_gradebook(data)
        if ln_typ == S.LN_TYP_MDL:
            flash(f'Mündliche Note "{name}" für {sl_zuordnung} angelegt – die Noten trägst du direkt hier ein.', "success")
            return redirect(url_for("grades.sl_muendlich", sl_key=sl_zuordnung))
        flash(f'Leistungsnachweis "{name}" erstellt.', "success")
        return redirect(url_for("grades.ln_detail", ln_idx=len(data["leistungsnachweise"]) - 1))
    return redirect(url_for("grades.ln_list"))


@grades_bp.route("/ln/<int:ln_idx>")
@login_required
def ln_detail(ln_idx):
    data = _require_gradebook()
    if ln_idx >= len(data["leistungsnachweise"]):
        abort(404)
    ln = data["leistungsnachweise"][ln_idx]
    if ln.get("ln_typ") == S.LN_TYP_MDL and ln.get("sl_zuordnung") in berechnung.SL_KEYS:
        # Mündliche Teilnoten are graded together in the SL view
        return redirect(url_for("grades.sl_muendlich", sl_key=ln["sl_zuordnung"]))
    if ln.get("nachtermin_von"):
        # Nachtermine are opened via their parent LN
        parent_idx, parent = _nt_parent(data, ln)
        if parent is None:
            abort(404)
        nr = next(i for i, (_, nt) in enumerate(_nachtermine(data, parent), start=1) if nt is ln)
        return redirect(url_for("grades.nachtermin_detail", ln_idx=parent_idx, nr=nr))
    changed = _bereinige_nachtermine(data, ln)
    # Students added later were appended at the end – keep the list alphabetical
    if _sort_ln_roster(ln):
        changed = True
    # Ensure aufgaben_tree exists (migrate legacy data on-the-fly)
    if "aufgaben_tree" not in ln:
        ln["aufgaben_tree"] = flat_to_tree(ln.get("aufgaben", []))
        changed = True
    if changed:
        _save_gradebook(data)
    nachtermine = [nt for _, nt in _nachtermine(data, ln)]
    # Students without Haupttermin grade who are assigned to a Nachtermin:
    # name → {nr, note_15, note_6} (the Nachtermin with a grade, else the latest one)
    nt_info = {}
    for nr, nt in enumerate(nachtermine, start=1):
        for ns in nt.get("schueler", []):
            if _has_note(berechnung.student_row(ln, ns["name"])):
                continue
            if ns["name"] in nt_info and nt_info[ns["name"]]["note_15"] is not None:
                continue
            nt_info[ns["name"]] = {"nr": nr, "note_15": ns.get("note_15"), "note_6": ns.get("note_6")}
    # For ABT LNs, compute per-student HJ-Schnitt
    abt_hj_schnitt = {}
    if ln.get("ln_typ") == S.LN_TYP_ABT:
        hj_noten = data.get("hj_noten", {})
        for s in ln.get("schueler", []):
            sname = s["name"]
            schnitt = berechnung.compute_abt_hj_schnitt(sname, hj_noten)
            if schnitt is not None:
                abt_hj_schnitt[sname] = round(schnitt, 2)
    return render_template("grades/ln_detail.html", ln=ln, ln_idx=ln_idx,
                           nachtermine=nachtermine, nt_info=nt_info,
                           nt_kandidaten=_nt_kandidaten(data, ln),
                           nachrueck_kandidaten=_ln_nachrueck_kandidaten(data, ln),
                           afb_values=S.AFB_VALUES,
                           grade_scale=S.GRADE_SCALE,
                           note15_to6=S.NOTE_15_TO_6,
                           rot_schwelle=_rot_schwelle(data),
                           abt_hj_schnitt=abt_hj_schnitt)


@grades_bp.route("/ln/<int:ln_idx>/schueler-nachruecken", methods=["POST"])
@login_required
def ln_schueler_nachruecken(ln_idx):
    """Add selected Stammdaten students who are missing in the LN roster."""
    data = _require_gradebook()
    if ln_idx >= len(data["leistungsnachweise"]):
        abort(404)
    ln = data["leistungsnachweise"][ln_idx]
    if ln.get("nachtermin_von"):
        abort(400)

    erlaubt = {k["name"] for k in _ln_nachrueck_kandidaten(data, ln)}
    gewaehlt = [n for n in request.form.getlist("student") if n in erlaubt]
    if not gewaehlt:
        flash("Bitte mindestens eine Schülerin / einen Schüler auswählen.", "warning")
        return redirect(url_for("grades.ln_detail", ln_idx=ln_idx))

    roster = ln.setdefault("schueler", [])
    for name in gewaehlt:
        roster.append(_ln_student_row(ln, name))
    _sort_ln_roster(ln)

    _save_gradebook(data)
    flash(f"{len(gewaehlt)} Schüler zum Leistungsnachweis hinzugefügt.", "success")
    return redirect(url_for("grades.ln_detail", ln_idx=ln_idx))


@grades_bp.route("/ln/<int:ln_idx>/aufgaben", methods=["POST"])
@login_required
def ln_aufgaben_speichern(ln_idx):
    """Save hierarchical task tree via JSON POST."""
    data = _require_gradebook()
    if ln_idx >= len(data["leistungsnachweise"]):
        abort(404)

    payload = request.get_json(force=True, silent=True)
    if not payload or "aufgaben_tree" not in payload:
        return {"ok": False, "error": "Invalid payload"}, 400

    # Persist noten_runden if provided
    if "noten_runden" in payload:
        data["leistungsnachweise"][ln_idx]["noten_runden"] = bool(payload["noten_runden"])

    # Sanitize and auto-label the incoming tree
    tree = [sanitize_node(n) for n in payload["aufgaben_tree"]]
    generate_labels(tree)

    # Build flat leaf list for backwards-compat (Excel writer, statistics)
    old_aufgaben = data["leistungsnachweise"][ln_idx].get("aufgaben", [])
    old_max = [float(a.get("max_punkte", 0)) for a in old_aufgaben]

    aufgaben = tree_to_flat(tree)
    data["leistungsnachweise"][ln_idx]["aufgaben_tree"] = tree
    data["leistungsnachweise"][ln_idx]["aufgaben"] = aufgaben

    # Adjust punkte arrays; scale values when max changed
    n = len(aufgaben)
    for s in data["leistungsnachweise"][ln_idx]["schueler"]:
        current = s.get("punkte", [])
        new_punkte = []
        for t_idx in range(n):
            val = current[t_idx] if t_idx < len(current) else None
            if val is not None and t_idx < len(old_max):
                om = old_max[t_idx]
                nm = aufgaben[t_idx]["max_punkte"]
                if om > 0 and nm > 0 and om != nm:
                    val = round(val * nm / om * 4) / 4
            new_punkte.append(val)
        s["punkte"] = new_punkte

    _save_gradebook(data)
    return {"ok": True}


@grades_bp.route("/ln/<int:ln_idx>/noten", methods=["POST"])
@login_required
def ln_noten_speichern(ln_idx):
    """Save student scores via JSON POST."""
    data = _require_gradebook()
    if ln_idx >= len(data["leistungsnachweise"]):
        abort(404)

    payload = request.get_json(force=True, silent=True)
    if not payload or "schueler" not in payload:
        return {"ok": False, "error": "Invalid payload"}, 400

    ln = data["leistungsnachweise"][ln_idx]
    runden = ln.get("noten_runden", True)
    gesperrt = set()
    if ln.get("nachtermin_von"):
        _, parent = _nt_parent(data, ln)
        if parent is not None:
            for s in parent.get("schueler", []):
                if _has_note(s) and not s.get("ignoriert"):
                    gesperrt.add(s["name"])
            for _, other in _nachtermine(data, parent):
                if other is not ln:
                    gesperrt |= {ns["name"] for ns in other.get("schueler", []) if _has_note(ns)}
    for incoming in payload["schueler"]:
        name = incoming.get("name")
        if name in gesperrt:
            continue
        for s in ln["schueler"]:
            if s["name"] == name:
                raw = incoming.get("punkte", [])
                s["punkte"] = [float(p) if p not in (None, "") else None for p in raw]
                # Recalculate grades server-side
                total = sum(p for p in s["punkte"] if p is not None)
                max_total = sum(a.get("max_punkte", 0) for a in ln["aufgaben"])
                has_any = any(p is not None for p in s["punkte"])
                s["note_15"] = S.percent_to_note15(total, max_total, runden=runden) if has_any else None
                s["note_6"] = S.note15_to_note6(s["note_15"]) if s["note_15"] is not None else None
                if ln.get("ln_typ") == S.LN_TYP_ABT:
                    # ABT: save Kürzel and Grenzfall-Bestätigung; never ignoriert
                    s["kuerzel"] = str(incoming.get("kuerzel") or "").strip()
                    s["ignoriert"] = False
                    s["abt_grenzfall_bestaetigt"] = bool(incoming.get("abt_grenzfall_bestaetigt", False))
                else:
                    s["ignoriert"] = bool(incoming.get("ignoriert", False))
                break

    _save_gradebook(data)
    return {"ok": True}


@grades_bp.route("/ln/<int:ln_idx>/runden", methods=["POST"])
@login_required
def ln_runden_speichern(ln_idx):
    """Toggle noten_runden flag for a LN via JSON POST."""
    data = _require_gradebook()
    if ln_idx >= len(data["leistungsnachweise"]):
        abort(404)
    payload = request.get_json(force=True, silent=True) or {}
    ln = data["leistungsnachweise"][ln_idx]
    ln["noten_runden"] = bool(payload.get("noten_runden", True))
    # Recalculate all existing notes
    runden = ln["noten_runden"]
    for s in ln["schueler"]:
        if s.get("punkte") and any(p is not None for p in s["punkte"]):
            total = sum(p for p in s["punkte"] if p is not None)
            max_total = sum(a.get("max_punkte", 0) for a in ln["aufgaben"])
            s["note_15"] = S.percent_to_note15(total, max_total, runden=runden)
            s["note_6"] = S.note15_to_note6(s["note_15"])
    _save_gradebook(data)
    return {"ok": True}


# ── Nachtermin ────────────────────────────────────────────────────────────────
#
# A Leistungsnachweis can have several Nachtermine. Each is stored as its own
# entry in data["leistungsnachweise"] (and its own Excel sheet) with
# nachtermin_von = sheet name of the parent; it is not an independent LN. Every
# student takes part in exactly one date: a grade in the Haupttermin always wins
# (see berechnung.effective_entry), and students graded there never join a
# Nachtermin.

def _nt_sheet_name(data: dict, parent_sheet: str) -> str:
    """Return a free sheet name for a new Nachtermin of *parent_sheet* (Excel: ≤ 31 chars)."""
    taken = {ln["sheet_name"].lower() for ln in data["leistungsnachweise"]}
    nr = 1
    while True:
        suffix = "_NT" if nr == 1 else f"_NT{nr}"
        candidate = "".join("_" if c in S.SHEET_NAME_INVALID else c
                            for c in parent_sheet[:S.SHEET_NAME_MAX - len(suffix)]) + suffix
        if candidate.lower() not in taken:
            return candidate
        nr += 1


def _find_ln_by_sheet(data: dict, sheet_name: str) -> tuple[int, dict] | tuple[None, None]:
    for i, ln in enumerate(data["leistungsnachweise"]):
        if ln["sheet_name"] == sheet_name:
            return i, ln
    return None, None


def _nachtermine(data: dict, parent_ln: dict) -> list[tuple[int, dict]]:
    """[(index in leistungsnachweise, NT ln)] of a parent LN, in creation order."""
    sheet = parent_ln["sheet_name"]
    return [(i, ln) for i, ln in enumerate(data["leistungsnachweise"])
            if ln.get("nachtermin_von") == sheet]


def _has_note(row: dict | None) -> bool:
    return bool(row) and row.get("note_15") is not None


def _bereinige_nachtermine(data: dict, parent_ln: dict) -> bool:
    """Remove students from Nachtermin rosters who got a grade in the Haupttermin
    and have nothing entered in the Nachtermin (e.g. Nachtermin created too early).
    Returns True if something changed."""
    changed = False
    for _, nt in _nachtermine(data, parent_ln):
        keep = []
        for ns in nt.get("schueler", []):
            in_parent = berechnung.student_row(parent_ln, ns["name"])
            nt_empty = not any(p is not None for p in ns.get("punkte") or []) and ns.get("note_15") is None
            if _has_note(in_parent) and not in_parent.get("ignoriert") and nt_empty:
                changed = True
                continue
            keep.append(ns)
        nt["schueler"] = keep
    return changed


def _nt_kandidaten(data: dict, parent_ln: dict, nt_ln: dict | None = None) -> list[dict]:
    """Students who may take part in a (new or given) Nachtermin: no grade in the
    Haupttermin and no grade in another Nachtermin of this LN."""
    others = [nt for _, nt in _nachtermine(data, parent_ln) if nt is not nt_ln]
    result = []
    for s in parent_ln.get("schueler", []):
        name = s["name"]
        if _has_note(s) and not s.get("ignoriert"):
            continue
        if any(_has_note(berechnung.student_row(nt, name)) for nt in others):
            continue
        result.append({"name": name, "ignoriert": bool(s.get("ignoriert"))})
    return result


def _nt_row(name: str, n_tasks: int) -> dict:
    return {"name": name, "punkte": [None] * n_tasks, "note_15": None, "note_6": None, "ignoriert": False}


def _nt_parent(data: dict, nt_ln: dict) -> tuple[int, dict] | tuple[None, None]:
    return _find_ln_by_sheet(data, nt_ln.get("nachtermin_von") or "")


def _get_nachtermin(data: dict, ln_idx: int, nr: int):
    """(parent_ln, nt_idx, nt_ln) for the nr-th (1-based) Nachtermin, or abort 404."""
    if ln_idx >= len(data["leistungsnachweise"]):
        abort(404)
    parent_ln = data["leistungsnachweise"][ln_idx]
    nts = _nachtermine(data, parent_ln)
    if nr < 1 or nr > len(nts):
        abort(404)
    nt_idx, nt_ln = nts[nr - 1]
    return parent_ln, nt_idx, nt_ln


@grades_bp.route("/ln/<int:ln_idx>/nachtermin", methods=["GET"])
@login_required
def nachtermin_erster(ln_idx):
    """Old link target: first Nachtermin of the LN."""
    return redirect(url_for("grades.nachtermin_detail", ln_idx=ln_idx, nr=1))


@grades_bp.route("/ln/<int:ln_idx>/nachtermin/<int:nr>", methods=["GET"])
@login_required
def nachtermin_detail(ln_idx, nr):
    """View/edit the nr-th Nachtermin of a parent LN."""
    data = _require_gradebook()
    if ln_idx >= len(data["leistungsnachweise"]):
        abort(404)
    parent_ln = data["leistungsnachweise"][ln_idx]
    nts = _nachtermine(data, parent_ln)
    if not nts or nr < 1 or nr > len(nts):
        flash("Diesen Nachtermin gibt es nicht.", "warning")
        return redirect(url_for("grades.ln_detail", ln_idx=ln_idx))
    nt_idx, nt_ln = nts[nr - 1]

    changed = _bereinige_nachtermine(data, parent_ln)
    if "aufgaben_tree" not in nt_ln:
        nt_ln["aufgaben_tree"] = flat_to_tree(nt_ln.get("aufgaben", []))
        changed = True
    if changed:
        _save_gradebook(data)

    # Students graded in another Nachtermin of this LN are locked here
    gesperrt = {}
    for other_nr, (_, other) in enumerate(nts, start=1):
        if other is nt_ln:
            continue
        for ns in other.get("schueler", []):
            if _has_note(ns):
                gesperrt.setdefault(ns["name"], f"hat Note im Nachtermin {other_nr}")

    members = {s["name"] for s in nt_ln.get("schueler", [])}
    kandidaten = [k for k in _nt_kandidaten(data, parent_ln, nt_ln)]
    for k in kandidaten:
        k["im_nt"] = k["name"] in members
    return render_template(
        "grades/nachtermin_detail.html",
        ln=nt_ln, ln_idx=nt_idx, nt_nr=nr, nt_count=len(nts),
        parent_ln=parent_ln, parent_ln_idx=ln_idx,
        gesperrt=gesperrt, kandidaten=kandidaten,
        afb_values=S.AFB_VALUES,
        grade_scale=S.GRADE_SCALE,
        note15_to6=S.NOTE_15_TO_6,
        rot_schwelle=_rot_schwelle(data),
    )


@grades_bp.route("/ln/<int:ln_idx>/nachtermin/anlegen", methods=["POST"])
@login_required
def nachtermin_anlegen(ln_idx):
    """Create a further Nachtermin for the given parent LN with the selected students."""
    data = _require_gradebook()
    if ln_idx >= len(data["leistungsnachweise"]):
        abort(404)
    parent_ln = data["leistungsnachweise"][ln_idx]
    if parent_ln.get("nachtermin_von") or parent_ln.get("ln_typ") in (S.LN_TYP_ABT, S.LN_TYP_MDL):
        abort(400)
    _bereinige_nachtermine(data, parent_ln)

    erlaubt = {k["name"] for k in _nt_kandidaten(data, parent_ln)}
    gewaehlt = [n for n in request.form.getlist("student") if n in erlaubt]
    if not gewaehlt:
        flash("Bitte mindestens eine Schülerin / einen Schüler ohne Note für den Nachtermin auswählen.", "warning")
        return redirect(url_for("grades.ln_detail", ln_idx=ln_idx))

    parent_aufgaben = copy.deepcopy(parent_ln.get("aufgaben") or [])
    n = len(parent_aufgaben)
    # Keep the order of the parent roster
    nt_schueler = [_nt_row(s["name"], n) for s in parent_ln["schueler"] if s["name"] in gewaehlt]

    nr = len(_nachtermine(data, parent_ln)) + 1
    nt_ln = {
        "name": parent_ln["name"] + (" (NT)" if nr == 1 else f" (NT{nr})"),
        "sheet_name": _nt_sheet_name(data, parent_ln["sheet_name"]),
        "ln_typ": parent_ln.get("ln_typ", "GLN"),
        "hj": parent_ln.get("hj"),
        "sl_zuordnung": parent_ln.get("sl_zuordnung"),
        "gln_slot": parent_ln.get("gln_slot"),
        "nachtermin_von": parent_ln["sheet_name"],
        "noten_runden": parent_ln.get("noten_runden", True),
        "datum": (request.form.get("datum") or "").strip()[:20],
        "thema": parent_ln.get("thema", ""),
        "aufgaben_tree": copy.deepcopy(parent_ln.get("aufgaben_tree") or []),
        "aufgaben": parent_aufgaben,
        "schueler": nt_schueler,
    }
    data["leistungsnachweise"].append(nt_ln)
    _save_gradebook(data)

    flash(f"Nachtermin {nr} für '{parent_ln['name']}' angelegt ({len(nt_schueler)} Schüler).", "success")
    return redirect(url_for("grades.nachtermin_detail", ln_idx=ln_idx, nr=nr))


@grades_bp.route("/ln/<int:ln_idx>/nachtermin/<int:nr>/schueler", methods=["POST"])
@login_required
def nachtermin_schueler(ln_idx, nr):
    """Change which students take part in a Nachtermin."""
    data = _require_gradebook()
    parent_ln, _, nt_ln = _get_nachtermin(data, ln_idx, nr)
    _bereinige_nachtermine(data, parent_ln)

    erlaubt = {k["name"] for k in _nt_kandidaten(data, parent_ln, nt_ln)}
    gewaehlt = {n for n in request.form.getlist("student") if n in erlaubt}
    bisher = {s["name"]: s for s in nt_ln.get("schueler", [])}
    n = len(nt_ln.get("aufgaben", []))
    nt_ln["schueler"] = [bisher.get(s["name"]) or _nt_row(s["name"], n)
                         for s in parent_ln["schueler"] if s["name"] in gewaehlt]
    _save_gradebook(data)
    flash(f"Teilnehmer des Nachtermins aktualisiert ({len(nt_ln['schueler'])} Schüler).", "success")
    return redirect(url_for("grades.nachtermin_detail", ln_idx=ln_idx, nr=nr))


@grades_bp.route("/ln/<int:ln_idx>/nachtermin/<int:nr>/loeschen", methods=["POST"])
@login_required
def nachtermin_loeschen(ln_idx, nr):
    """Delete the nr-th Nachtermin of the given parent LN."""
    data = _require_gradebook()
    parent_ln, nt_idx, _ = _get_nachtermin(data, ln_idx, nr)
    data["leistungsnachweise"].pop(nt_idx)
    _save_gradebook(data)
    flash(f"Nachtermin {nr} gelöscht.", "info")
    parent_idx, _ = _find_ln_by_sheet(data, parent_ln["sheet_name"])
    return redirect(url_for("grades.ln_detail", ln_idx=parent_idx))


# ── Moodle-Import ─────────────────────────────────────────────────────────────

@grades_bp.route("/ln/moodle-import", methods=["GET", "POST"])
@login_required
def moodle_import_ln():
    data = _require_gradebook()
    form = MoodleImportForm()

    if form.validate_on_submit():
        files = request.files.getlist("files")
        if not files or all(f.filename == "" for f in files):
            flash("Bitte mindestens eine Moodle-Datei hochladen.", "warning")
            return render_template("grades/moodle_import.html", form=form)

        # Parse all uploaded files
        parsed_files = []
        parse_errors = []
        for f in files:
            if f.filename == "":
                continue
            try:
                result = moodle_parser.parse_moodle_file(f.read(), f.filename)
                parsed_files.append(result)
            except moodle_parser.MoodleParseError as exc:
                parse_errors.append(f"{f.filename}: {exc}")

        if parse_errors:
            for err in parse_errors:
                flash(err, "danger")
            return render_template("grades/moodle_import.html", form=form)

        if not parsed_files:
            flash("Keine gültigen Moodle-Dateien gefunden.", "warning")
            return render_template("grades/moodle_import.html", form=form)

        # Merge A/B groups
        merged = moodle_parser.merge_files(parsed_files)

        # Build LN name / sheet
        name = form.name.data.strip()
        ln_typ = form.ln_typ.data
        hj = form.hj.data if ln_typ == "GLN" else None
        sl_zuordnung = form.sl_zuordnung.data if ln_typ == "KLN" else None

        taken = {ln["sheet_name"].lower() for ln in data["leistungsnachweise"]}
        if (S.LN_SHEET_PREFIX + name).lower() in taken:
            flash("Ein Leistungsnachweis mit diesem Namen existiert bereits.", "warning")
            return render_template("grades/moodle_import.html", form=form)
        sheet_name = S.safe_sheet_name(S.LN_SHEET_PREFIX + name, taken)  # Excel: ≤ 31 chars

        # Build Aufgaben from parsed tasks
        task_list = merged.get("tasks", [])
        from app.grades.aufgaben import sanitize_node, generate_labels, tree_to_flat
        aufgaben_tree = []
        for t in task_list:
            aufgaben_tree.append(sanitize_node({
                "label": "",
                "title": t["name"],
                "max_punkte": t["max_punkte"],
                "afb": "",
                "children": [],
            }))
        generate_labels(aufgaben_tree)
        aufgaben = tree_to_flat(aufgaben_tree)

        # Match Moodle students to Stammdaten
        ln_target_hj = _ln_target_hj({"ln_typ": ln_typ, "hj": hj, "sl_zuordnung": sl_zuordnung})
        if ln_target_hj:
            aktiv = _students_active_in_hj(data["stammdaten"], ln_target_hj)
        else:
            aktiv = [s for s in data["stammdaten"] if _student_is_currently_active(s)]
        matched, unmatched_moodle = moodle_parser.match_students(
            merged.get("students", []), aktiv
        )

        # Build reverse map: stammdaten_idx → moodle_student
        sd_to_moodle: dict = {sd_idx: merged["students"][m_idx]
                              for m_idx, sd_idx in matched.items()}

        n_tasks = len(aufgaben)
        schueler = []
        for sd_idx, s in enumerate(aktiv):
            ms = sd_to_moodle.get(sd_idx)
            punkte: list = []
            if ms and task_list:
                for t in task_list:
                    val = ms["punkte"].get(t["name"])
                    punkte.append(float(val) if val is not None else None)
            else:
                punkte = [None] * n_tasks

            total = sum(p for p in punkte if p is not None) if punkte else 0
            max_total = sum(a.get("max_punkte", 0) for a in aufgaben)
            note_15 = S.percent_to_note15(total, max_total) if ms and any(p is not None for p in punkte) else None
            note_6 = S.note15_to_note6(note_15) if note_15 is not None else None

            schueler.append({
                "name": f"{s['nachname']}, {s['vorname']}",
                "punkte": punkte,
                "note_15": note_15,
                "note_6": note_6,
            })

        data["leistungsnachweise"].append({
            "sheet_name": sheet_name,
            "name": name,
            "ln_typ": ln_typ,
            "hj": hj,
            "sl_zuordnung": sl_zuordnung,
            "aufgaben": aufgaben,
            "aufgaben_tree": aufgaben_tree,
            "schueler": schueler,
        })
        _save_gradebook(data)

        n_matched = len(matched)
        n_files = len(parsed_files)
        flash(
            f'Moodle-Import "{name}" abgeschlossen: {n_files} Datei(en), '
            f'{n_matched} von {len(aktiv)} Schülern zugeordnet.',
            "success",
        )
        if unmatched_moodle:
            names = ", ".join(f"{m['nachname']}, {m['vorname']}" for m in unmatched_moodle)
            flash(f"Nicht zugeordnete Moodle-Einträge (kein Schüler in Stammdaten): {names}", "warning")

        return redirect(url_for("grades.ln_detail", ln_idx=len(data["leistungsnachweise"]) - 1))

    return render_template("grades/moodle_import.html", form=form)


# ── informatik.book-Import (nur Admins) ───────────────────────────────────────

_BUCH_IMPORT_KEY = "_buch_import"   # geparster Export bis zur Bestätigung der Zuordnung


def _require_admin() -> None:
    if not current_user.is_authenticated or not current_user.is_admin:
        abort(403)


def _buch_pending(data: dict) -> dict | None:
    """Der hochgeladene, noch nicht bestätigte Export – nur für die Klasse, für die er hochgeladen wurde."""
    pending = session.get(_BUCH_IMPORT_KEY)
    if not pending or pending.get("klasse_idx") != _get_active_index():
        return None
    return pending


def _buch_ln_punkte(test: dict, sid: str | None) -> tuple[list, list]:
    """Punkte je Aufgabe (Reihenfolge wie test['aufgaben']) und offene Aufgaben eines Buch-Schülers."""
    erg = test["ergebnisse"].get(sid) if sid else None
    if not erg:
        return [None] * len(test["aufgaben"]), []
    # JSON in der Session macht aus int-Schlüsseln Strings
    punkte = {str(k): v for k, v in erg["punkte"].items()}
    return [punkte.get(str(a["nr"])) for a in test["aufgaben"]], erg.get("offen", [])


def _buch_noten(punkte: list, max_total: float, runden: bool) -> tuple:
    if not any(p is not None for p in punkte):
        return None, None
    total = sum(p for p in punkte if p is not None)
    note_15 = S.percent_to_note15(total, max_total, runden=runden)
    return note_15, S.note15_to_note6(note_15)


def _buch_tests_ansicht(data: dict, pending: dict) -> list[dict]:
    existing = {ln["sheet_name"]: i for i, ln in enumerate(data["leistungsnachweise"])}
    importiert = data.get("buch_importiert") or {}
    modus = data.get("modus", "klasse")
    tests = []
    for i, t in enumerate(pending["tests"]):
        sheet = importiert.get(t["key"])
        ln_idx = existing.get(sheet) if sheet else None
        vorgabe = buch_import.vorschlag_einordnung(t["datum"])
        if modus == "kurs":
            vorgabe["ln_typ"] = "GLN"
        tests.append({
            "i": i, **t,
            "max_total": sum(a["max"] for a in t["aufgaben"]),
            "n_geschrieben": len(t["ergebnisse"]),
            "n_offen": sum(1 for e in t["ergebnisse"].values() if e.get("offen")),
            "ln_idx": ln_idx,
            "ln_name": data["leistungsnachweise"][ln_idx]["name"] if ln_idx is not None else None,
            "vorgabe": vorgabe,
        })
    return tests


@grades_bp.route("/ln/buch-import", methods=["GET", "POST"])
@login_required
def buch_import_ln():
    _require_admin()
    data = _require_gradebook()
    if request.method == "POST":
        f = request.files.get("file")
        if not f or not f.filename:
            flash("Bitte die Exportdatei aus dem informatik.book hochladen.", "warning")
            return redirect(url_for("grades.buch_import_ln"))
        try:
            parsed = buch_import.parse_buch_csv(f.read())
        except buch_import.BuchParseError as exc:
            flash(str(exc), "danger")
            return redirect(url_for("grades.buch_import_ln"))
        parsed["klasse_idx"] = _get_active_index()
        parsed["schueler"] = [[sid, oss] for sid, oss in parsed["schueler"].items()]
        session[_BUCH_IMPORT_KEY] = parsed
        session.modified = True
        return redirect(url_for("grades.buch_import_zuordnung"))
    return render_template("grades/buch_import.html", pending=_buch_pending(data), data=data)


@grades_bp.route("/ln/buch-import/zuordnung", methods=["GET", "POST"])
@login_required
def buch_import_zuordnung():
    _require_admin()
    data = _require_gradebook()
    pending = _buch_pending(data)
    if pending is None:
        flash("Bitte zuerst die Exportdatei hochladen.", "warning")
        return redirect(url_for("grades.buch_import_ln"))

    schueler = {sid: oss for sid, oss in pending["schueler"]}
    namen = [f"{s['nachname']}, {s['vorname']}" for s in data["stammdaten"]]
    gespeichert = data.get("buch_zuordnung") or {}
    tests = _buch_tests_ansicht(data, pending)

    if request.method == "POST":
        if request.form.get("aktion") == "verwerfen":
            session.pop(_BUCH_IMPORT_KEY, None)
            flash("Import verworfen.", "info")
            return redirect(url_for("grades.ln_list"))

        # 1) Zuordnung übernehmen und prüfen
        neu: dict = {}
        for i, (sid, _) in enumerate(pending["schueler"]):
            wert = request.form.get(f"z_{i}", "")
            neu[sid] = wert if wert in namen else ""
        doppelt = sorted({n for n in neu.values() if n and list(neu.values()).count(n) > 1})
        if doppelt:
            flash("Mehrfach zugeordnet: " + "; ".join(doppelt) + ". Bitte korrigieren.", "danger")
            return _buch_zuordnung_seite(data, pending, tests, schueler, namen,
                                         {sid: {"name": n, "art": "formular", "score": 0} for sid, n in neu.items()})
        zuordnung = dict(gespeichert)
        zuordnung.update(neu)
        data["buch_zuordnung"] = zuordnung
        oss_namen = dict(data.get("buch_oss_namen") or {})
        oss_namen.update(schueler)
        data["buch_oss_namen"] = oss_namen
        sid_von_name = {n: sid for sid, n in neu.items() if n}

        # 2) Leistungsnachweise anlegen bzw. aktualisieren
        importiert = dict(data.get("buch_importiert") or {})
        modus = data.get("modus", "klasse")
        sheet_names = {ln["sheet_name"] for ln in data["leistungsnachweise"]}
        angelegt, aktualisiert, offen_hinweise = [], [], []
        for t in tests:
            pre = f"t_{t['i']}_"
            if t["ln_idx"] is not None:
                if not request.form.get(pre + "update"):
                    continue
                ln = data["leistungsnachweise"][t["ln_idx"]]
                maxe = [a.get("max_punkte") for a in ln.get("aufgaben", [])]
                if maxe != [a["max"] for a in t["aufgaben"]]:
                    flash(f'„{ln["name"]}“ nicht aktualisiert: Die Aufgaben passen nicht mehr zum Test im Buch.',
                          "warning")
                    continue
                max_total = sum(maxe)
                for row in ln["schueler"]:
                    sid = sid_von_name.get(row["name"])
                    if not sid or sid not in t["ergebnisse"]:
                        continue
                    punkte, offen = _buch_ln_punkte(t, sid)
                    row["punkte"] = punkte
                    row["note_15"], row["note_6"] = _buch_noten(punkte, max_total, ln.get("noten_runden", True))
                    if offen:
                        offen_hinweise.append(f'{ln["name"]}: {row["name"]}')
                aktualisiert.append(ln["name"])
                continue

            if not request.form.get(pre + "import"):
                continue
            name = (request.form.get(pre + "name") or t["titel"]).strip()[:80]
            ln_typ = request.form.get(pre + "typ", "KLN")
            if ln_typ not in ("GLN", "KLN", "ABT"):
                ln_typ = "KLN"
            gln_slot = hj = sl_zuordnung = None
            if ln_typ == "GLN" and modus == "kurs":
                gln_slot = request.form.get(pre + "slot", "GLN1")
                hj = berechnung.gln_slot_to_hj(gln_slot)
            elif ln_typ == "GLN":
                hj = request.form.get(pre + "hj", "HJ1")
                hj = hj if hj in ("HJ1", "HJ2") else "HJ1"
            elif ln_typ == "KLN":
                sl_zuordnung = request.form.get(pre + "sl", "SL1")
                sl_zuordnung = sl_zuordnung if sl_zuordnung in ("SL1", "SL2", "SL3", "SL4") else "SL1"
            sheet_name = S.LN_SHEET_PREFIX + name
            if not name or sheet_name in sheet_names:
                flash(f'„{name}“ nicht angelegt: Ein Leistungsnachweis mit diesem Namen existiert bereits.',
                      "warning")
                continue
            sheet_names.add(sheet_name)

            aufgaben_tree = [sanitize_node({"label": "", "title": a["titel"], "max_punkte": a["max"],
                                            "afb": "", "children": []}) for a in t["aufgaben"]]
            generate_labels(aufgaben_tree)
            aufgaben = tree_to_flat(aufgaben_tree)
            max_total = sum(a["max"] for a in t["aufgaben"])
            runden = ln_typ != "ABT"

            target_hj = _ln_target_hj({"ln_typ": ln_typ, "hj": hj, "sl_zuordnung": sl_zuordnung})
            aktiv = (_students_active_in_hj(data["stammdaten"], target_hj) if target_hj
                     else [s for s in data["stammdaten"] if _student_is_currently_active(s)])
            ln_schueler = []
            for s in aktiv:
                voll = f"{s['nachname']}, {s['vorname']}"
                punkte, offen = _buch_ln_punkte(t, sid_von_name.get(voll))
                note_15, note_6 = _buch_noten(punkte, max_total, runden)
                if offen:
                    offen_hinweise.append(f"{name}: {voll}")
                ln_schueler.append({"name": voll, "punkte": punkte, "note_15": note_15, "note_6": note_6})

            data["leistungsnachweise"].append({
                "sheet_name": sheet_name, "name": name, "ln_typ": ln_typ, "hj": hj, "gln_slot": gln_slot,
                "sl_zuordnung": sl_zuordnung, "nachtermin_von": None, "noten_runden": runden,
                "thema": t["titel"], "datum": t["datum"],
                "aufgaben": aufgaben, "aufgaben_tree": aufgaben_tree, "schueler": ln_schueler,
            })
            importiert[t["key"]] = sheet_name
            angelegt.append(name)

        data["buch_importiert"] = importiert
        _save_gradebook(data)
        session.pop(_BUCH_IMPORT_KEY, None)

        n_zu = sum(1 for n in neu.values() if n)
        teile = [f"Zuordnung gespeichert ({n_zu} von {len(neu)} Buch-Schülern zugeordnet)"]
        if angelegt:
            teile.append("angelegt: " + ", ".join(angelegt))
        if aktualisiert:
            teile.append("aktualisiert: " + ", ".join(aktualisiert))
        flash("informatik.book-Import: " + "; ".join(teile)
              + ". Die Zuordnung wird mit der Notendatei gespeichert – Datei danach exportieren.", "success")
        if offen_hinweise:
            flash("Noch nicht fertig korrigiert im Buch (Punkte vorläufig): " + "; ".join(offen_hinweise),
                  "warning")
        return redirect(url_for("grades.ln_list"))

    vorschlag = buch_import.zuordnen(schueler, namen, gespeichert)
    return _buch_zuordnung_seite(data, pending, tests, schueler, namen, vorschlag)


def _buch_zuordnung_seite(data, pending, tests, schueler, namen, vorschlag):
    zeilen = []
    for i, (sid, oss) in enumerate(pending["schueler"]):
        geschrieben = [t["titel"] for t in pending["tests"] if sid in t["ergebnisse"]]
        zeilen.append({"i": i, "sid": sid, "oss": oss, "geschrieben": geschrieben, **vorschlag[sid]})
    zugeordnet = {z["name"] for z in zeilen if z["name"]}
    ohne_buch = [n for n in namen if n not in zugeordnet]
    return render_template(
        "grades/buch_zuordnung.html", zeilen=zeilen, namen=namen, tests=tests, klasse=pending.get("klasse", ""),
        ohne_buch=ohne_buch, modus=data.get("modus", "klasse"), hj_choices=HJ_CHOICES, sl_choices=SL_CHOICES,
        gln_slot_choices=GLN_SLOT_CHOICES, typ_choices=LN_TYP_CHOICES,
        offen_noetig=any(z["art"] in ("vorschlag", "keine") for z in zeilen),
    )


# ── Helper ────────────────────────────────────────────────────────────────────

def _as_int(note):
    return int(note) if note is not None and note == int(note) else note


def _effective_note15(ln: dict, student_name: str, lns: list):
    """Counting grade of a student for an LN (Haupttermin or Nachtermin; None if ignored)."""
    return _as_int(berechnung.effective_entry(student_name, ln, lns)[0])


def _get_student_note(ln: dict, student_name: str, lns: list) -> tuple:
    """Return (note_15, ignoriert) for display – a grade from a Nachtermin
    included; an ignored grade is returned with ignoriert=True."""
    return tuple(_note_col(ln, student_name, lns)[k] for k in ("note_15", "ignoriert"))


def _kurs_slot_note(lns: list, slot: str, student_name: str):
    """Kurs: grade of a student for a GLN slot (Haupttermin or Nachtermin)."""
    result = None
    for ln in lns:
        if ln.get("gln_slot") == slot and not ln.get("nachtermin_von"):
            note = _effective_note15(ln, student_name, lns)
            if note is not None:
                result = note
    return result


def _note_col(ln: dict, student_name: str, lns: list) -> dict:
    """Overview cell: {note_15, ignoriert, nt} – nt is the Nachtermin number if the grade comes from one."""
    note, ignoriert, nt_nr = berechnung.effective_entry(student_name, ln, lns)
    if note is None and ignoriert:
        note = (berechnung.student_row(ln, student_name) or {}).get("note_15")  # shown struck through
    return {"note_15": _as_int(note), "ignoriert": ignoriert, "nt": nt_nr}


# ── SL-Detailseite ────────────────────────────────────────────────────────────

@grades_bp.route("/sl/<sl_key>")
@login_required
def sl_detail(sl_key):
    if sl_key not in ("SL1", "SL2", "SL3", "SL4"):
        abort(404)
    data = _require_gradebook()
    lns = data.get("leistungsnachweise", [])
    mdl_noten = data.get("mdl_noten") or {}
    gw = berechnung.get_gewichtung(data)
    kln_weights = berechnung.get_kln_weights(data, sl_key)
    mdl_lns = berechnung.mdl_lns_for_sl(lns, sl_key)

    sl_noten_actual = data.get("sl_noten_actual") or {}
    kln_list = [ln for ln in lns
                if ln.get("ln_typ") == "KLN" and ln.get("sl_zuordnung") == sl_key
                and not ln.get("nachtermin_von")]
    students = _students_active_in_hj(data.get("stammdaten", []), _sl_key_to_hj(sl_key))

    _prev_sl = {"SL2": "SL1", "SL3": "SL2", "SL4": "SL3"}
    prev_sl_key = _prev_sl.get(sl_key)

    rows = []
    for s in students:
        name = f"{s['nachname']}, {s['vorname']}"
        kln_cols = []
        for ln in kln_list:
            note_15, ignoriert = _get_student_note(ln, name, lns)
            kln_cols.append({"ln_name": ln["name"], "note_15": note_15, "ignoriert": ignoriert})

        # Weighted KLN mean using kln_weights
        kln_mean = berechnung.kln_mean_for_sl(name, sl_key, lns, kln_weights)

        mdl = mdl_noten.get(name, {}).get(sl_key)
        mdl_eff, mdl_status = berechnung.mdl_for(data, name, sl_key)
        prev_mdl = None
        if prev_sl_key:
            prev_val, _ = berechnung.mdl_for(data, name, prev_sl_key)
            prev_mdl = berechnung.round_note15(prev_val)
        sl_raw = berechnung.sl_note_for(data, name, sl_key)
        sl_note_15 = berechnung.round_note15(sl_raw)
        sl_actual = sl_noten_actual.get(name, {}).get(sl_key)

        rows.append({
            "name": name,
            "kln_cols": kln_cols,
            "kln_mean": round(kln_mean, 2) if kln_mean is not None else None,
            "kln_mean_raw": kln_mean,
            "mdl": mdl,
            "mdl_eff": mdl_eff,
            "mdl_status": mdl_status,
            "prev_mdl": prev_mdl,
            "sl_raw": sl_raw,
            "sl_note_15": sl_note_15,
            "sl_actual": sl_actual,
        })

    return render_template(
        "grades/sl_detail.html",
        sl_key=sl_key,
        kln_list=kln_list,
        mdl_lns=mdl_lns,
        rows=rows,
        gewichtung=gw,
        gw_model=gewichtung_ui.build_model(data),
        note15_to6=S.NOTE_15_TO_6,
        rot_schwelle=_rot_schwelle(data),
    )


# ── Mündliche Teilnoten pro SL ────────────────────────────────────────────────

@grades_bp.route("/sl/<sl_key>/muendlich")
@login_required
def sl_muendlich(sl_key):
    if sl_key not in berechnung.SL_KEYS:
        abort(404)
    data = _require_gradebook()
    lns = data.get("leistungsnachweise", [])
    mdl_noten = data.get("mdl_noten") or {}
    mdl_lns = berechnung.mdl_lns_for_sl(lns, sl_key)
    mdl_weights = berechnung.get_mdl_weights(data, sl_key)
    kln_weights = berechnung.get_kln_weights(data, sl_key)
    students = _students_active_in_hj(data.get("stammdaten", []), _sl_key_to_hj(sl_key))

    rows = []
    for s in students:
        name = f"{s['nachname']}, {s['vorname']}"
        cols = []
        for ln in mdl_lns:
            note_15, ignoriert = _get_student_note(ln, name, lns)
            in_ln = any(x["name"] == name for x in ln.get("schueler", []))
            cols.append({"note_15": note_15, "ignoriert": ignoriert, "in_ln": in_ln})
        mean = berechnung.mdl_mean_for_sl(name, sl_key, lns, mdl_weights)
        sl_raw = berechnung.sl_note_for(data, name, sl_key)
        rows.append({
            "name": name,
            "cols": cols,
            "mean": mean,
            "final": mdl_noten.get(name, {}).get(sl_key),
            # For the live SL proposal on the page
            "kln_mean_raw": berechnung.kln_mean_for_sl(name, sl_key, lns, kln_weights),
            "sl_raw": sl_raw,
            "sl_note_15": berechnung.round_note15(sl_raw),
        })

    gw_model = gewichtung_ui.build_model(data)
    mdl_formel = " + ".join(f"{it['pct']:g} % {it['name']}" for it in gw_model["sl"][sl_key]["mdl"])
    return render_template(
        "grades/sl_muendlich.html",
        sl_key=sl_key,
        mdl_lns=mdl_lns,
        mdl_weights=mdl_weights,
        rows=rows,
        gw_model=gw_model,
        mdl_formel=mdl_formel,
        gewichtung=berechnung.get_gewichtung(data),
        rot_schwelle=_rot_schwelle(data),
    )


def _int_note(v, lo=0, hi=15):
    """Parse a grade from JSON; None for empty. Raises ValueError when out of range."""
    if v is None or v == "":
        return None
    n = int(v)
    if not lo <= n <= hi:
        raise ValueError(f"Note {n} liegt nicht zwischen {lo} und {hi}.")
    return n


@grades_bp.route("/api/mdl-teilnoten/speichern", methods=["POST"])
@login_required
def mdl_teilnoten_speichern():
    """Save mündliche Teilnoten (MDL LNs) and the final mündliche Note of one SL."""
    data = _require_gradebook()
    payload = request.get_json(force=True, silent=True)
    if not isinstance(payload, dict):
        return {"ok": False, "error": "Invalid payload"}, 400
    sl_key = payload.get("sl_key")
    if sl_key not in berechnung.SL_KEYS:
        return {"ok": False, "error": "Invalid sl_key"}, 400
    lns_by_sheet = {ln["sheet_name"]: ln for ln in
                    berechnung.mdl_lns_for_sl(data.get("leistungsnachweise", []), sl_key)}
    mdl_noten = data.setdefault("mdl_noten", {})
    try:
        for item in payload.get("schueler", []):
            name = item.get("name")
            if not name:
                continue
            for sheet, val in (item.get("teilnoten") or {}).items():
                ln = lns_by_sheet.get(sheet)
                if ln is None:
                    return {"ok": False, "error": f"Unbekannte mündliche Note: {sheet}"}, 400
                note = _int_note(val)
                entry = next((x for x in ln["schueler"] if x["name"] == name), None)
                if entry is None:
                    if note is None:
                        continue
                    entry = {"name": name, "punkte": [], "note_15": None, "note_6": None}
                    ln["schueler"].append(entry)
                entry["note_15"] = note
                entry["note_6"] = S.note15_to_note6(note) if note is not None else None
            if "final" in item:
                mdl_noten.setdefault(name, {})[sl_key] = _int_note(item.get("final"))
    except (TypeError, ValueError) as exc:
        return {"ok": False, "error": str(exc)}, 400
    _save_gradebook(data)
    return {"ok": True}


@grades_bp.route("/api/mdl-noten/speichern", methods=["POST"])
@login_required
def mdl_noten_speichern():
    data = _require_gradebook()
    payload = request.get_json(force=True, silent=True)
    if not payload:
        return {"ok": False, "error": "Invalid payload"}, 400
    sl_key = payload.get("sl_key")
    if sl_key not in ("SL1", "SL2", "SL3", "SL4"):
        return {"ok": False, "error": "Invalid sl_key"}, 400
    mdl_noten = data.setdefault("mdl_noten", {})
    sl_noten_actual = data.setdefault("sl_noten_actual", {})
    try:
        for item in payload.get("schueler", []):
            name = item.get("name")
            if not name:
                continue
            # "note" is omitted when the mündliche Note is managed via Teilnoten
            if "note" in item:
                mdl_noten.setdefault(name, {})[sl_key] = _int_note(item.get("note"))
            if "sl_actual" in item:
                sl_noten_actual.setdefault(name, {})[sl_key] = _int_note(item.get("sl_actual"))
    except (TypeError, ValueError) as exc:
        return {"ok": False, "error": str(exc)}, 400
    _save_gradebook(data)
    return {"ok": True}


# ── SL-Notenzettel drucken ────────────────────────────────────────────────────

@grades_bp.route("/sl/<sl_key>/druck")
@login_required
def sl_druck(sl_key):
    if sl_key not in ("SL1", "SL2", "SL3", "SL4"):
        abort(404)
    data = _require_gradebook()

    layout = request.args.get("layout", 1, type=int)
    if layout not in (1, 2, 4):
        layout = 1

    lns = data.get("leistungsnachweise", [])
    mdl_noten = data.get("mdl_noten") or {}
    sl_noten_actual = data.get("sl_noten_actual") or {}
    gw = berechnung.get_gewichtung(data)

    kln_list = [ln for ln in lns
                if ln.get("ln_typ") == "KLN" and ln.get("sl_zuordnung") == sl_key]
    students = _students_active_in_hj(data.get("stammdaten", []), _sl_key_to_hj(sl_key))

    # Build teacher display name from user profile
    lehrkraft_parts = []
    if current_user.lehrer_vorname:
        lehrkraft_parts.append(current_user.lehrer_vorname)
    if current_user.lehrer_nachname:
        lehrkraft_parts.append(current_user.lehrer_nachname)
    if not lehrkraft_parts:
        lehrkraft_parts.append(current_user.username)
    lehrkraft = " ".join(lehrkraft_parts)

    schueler_data = []
    for s in students:
        name = f"{s['nachname']}, {s['vorname']}"
        kln_noten = []
        for ln in kln_list:
            note_15, ignoriert = _get_student_note(ln, name, lns)
            kln_noten.append({
                "name": ln["name"],
                "note_15": note_15,
                "ignoriert": ignoriert,
            })

        mdl_note = berechnung.round_note15(berechnung.mdl_for(data, name, sl_key)[0])
        sl_raw = berechnung.sl_note_for(data, name, sl_key)
        sl_note_15 = berechnung.round_note15(sl_raw)
        sl_actual = sl_noten_actual.get(name, {}).get(sl_key)

        schueler_data.append({
            "name": name,
            "mdl_note": mdl_note,
            "kln_noten": kln_noten,
            "sl_note_15": sl_note_15,
            "sl_note_6": S.note15_to_note6(sl_note_15) if sl_note_15 is not None else None,
            "sl_actual": sl_actual,
        })

    try:
        pdf_bytes = generate_sl_zettel_pdf(
            klasse=data.get("klasse", ""),
            fach=data.get("fach", ""),
            lehrkraft=lehrkraft,
            sl_key=sl_key,
            schueler=schueler_data,
            note15_to6=S.NOTE_15_TO_6,
            layout=layout,
        )
    except RuntimeError as exc:
        flash(str(exc), "danger")
        return redirect(url_for("grades.sl_detail", sl_key=sl_key))

    klasse_safe = "".join(c for c in data.get("klasse", "Klasse") if c.isalnum() or c in "-_")
    filename = f"SL-Notenzettel_{sl_key}_{klasse_safe}.pdf"
    return send_file(
        io.BytesIO(pdf_bytes),
        mimetype="application/pdf",
        as_attachment=False,
        download_name=filename,
    )


# ── HJ-Übersicht ──────────────────────────────────────────────────────────────

# ── Korn-Export Klasse (HJ1, HJ2, Schuljahr) ──────────────────────────────────

@grades_bp.route("/korn-export/<mode>")
@login_required
def klasse_korn_export(mode):
    """mode: 'hj1' | 'hj2' | 'schuljahr'"""
    import openpyxl
    from flask import make_response

    if mode not in ("hj1", "hj2", "schuljahr"):
        abort(404)
    data = _require_gradebook()
    if data.get("modus") == "kurs":
        abort(400)

    lns             = data.get("leistungsnachweise", [])
    hj_noten        = data.get("hj_noten") or {}
    verhalten_noten = data.get("verhalten_noten") or {}
    mitarbeit_noten = data.get("mitarbeit_noten") or {}
    sl_noten_actual = data.get("sl_noten_actual") or {}
    sj_noten_actual = data.get("schuljahr_noten_actual") or {}

    if mode == "schuljahr":
        hj_key   = None
        sl1_key2 = None
        sl2_key2 = None
        # Korn2 annual export uses annual note + GLN from HJ2 only.
        students = _students_active_in_hj(data.get("stammdaten", []), "HJ2")
        gln_list = [ln for ln in lns if ln.get("ln_typ") == "GLN"
                    and ln.get("hj") == "HJ2" and not ln.get("nachtermin_von")]
    else:
        hj_key   = "HJ1" if mode == "hj1" else "HJ2"
        sl1_key2, sl2_key2 = ("SL1", "SL2") if hj_key == "HJ1" else ("SL3", "SL4")
        students = _students_active_in_hj(data.get("stammdaten", []), hj_key)
        gln_list = [ln for ln in lns if ln.get("ln_typ") == "GLN"
                    and ln.get("hj") == hj_key and not ln.get("nachtermin_von")]

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = mode.upper()

    gln_headers = [ln.get("name", f"GLN{i+1}") for i, ln in enumerate(gln_list[:3])]
    while len(gln_headers) < 3:
        gln_headers.append(f"GLN{len(gln_headers)+1}")

    if mode == "schuljahr":
        headers = ["Name", "Note", "Verhalten", "Mitarbeit"] + gln_headers
    else:
        headers = ["Name", "Note", "Verhalten", "Mitarbeit"] + gln_headers + [sl1_key2, sl2_key2]
    ws.append(headers)

    for s in students:
        name = f"{s['nachname']}, {s['vorname']}"
        if mode == "schuljahr":
            note = sj_noten_actual.get(name)
            verh_hj2 = verhalten_noten.get(name, {}).get("HJ2")
            verh_hj1 = verhalten_noten.get(name, {}).get("HJ1")
            mit_hj2 = mitarbeit_noten.get(name, {}).get("HJ2")
            mit_hj1 = mitarbeit_noten.get(name, {}).get("HJ1")
            verhalten = verh_hj2 if verh_hj2 is not None else verh_hj1
            mitarbeit = mit_hj2 if mit_hj2 is not None else mit_hj1
        else:
            note      = hj_noten.get(name, {}).get(hj_key)
            verhalten = verhalten_noten.get(name, {}).get(hj_key)
            mitarbeit = mitarbeit_noten.get(name, {}).get(hj_key)

        gln_notes = []
        for ln in gln_list[:3]:
            gln_notes.append(_effective_note15(ln, name, lns))
        while len(gln_notes) < 3:
            gln_notes.append(None)

        if mode == "schuljahr":
            ws.append([name, note, verhalten, mitarbeit] + gln_notes)
        else:
            sl_notes = [sl_noten_actual.get(name, {}).get(sl1_key2),
                        sl_noten_actual.get(name, {}).get(sl2_key2)]
            ws.append([name, note, verhalten, mitarbeit] + gln_notes + sl_notes)

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)

    fach     = data.get("fach", "Noten")
    klasse   = data.get("klasse", "Klasse")
    filename = f"Korn_{klasse}_{fach}_{mode}.xlsx"
    response = make_response(buf.read())
    response.headers["Content-Type"] = (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    response.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


@grades_bp.route("/uebersicht/<hj>")
@login_required
def uebersicht(hj):
    if hj not in ("hj1", "hj2"):
        abort(404)
    data = _require_gradebook()
    lns = data.get("leistungsnachweise", [])
    mdl_noten = data.get("mdl_noten") or {}
    hj_noten = data.get("hj_noten") or {}
    gw = berechnung.get_gewichtung(data)

    hj_key = "HJ1" if hj == "hj1" else "HJ2"
    sl1_key, sl2_key = ("SL1", "SL2") if hj_key == "HJ1" else ("SL3", "SL4")

    gln_list = [ln for ln in lns if ln.get("ln_typ") == "GLN" and ln.get("hj") == hj_key
                and not ln.get("nachtermin_von")]
    sl1_list = [ln for ln in lns if ln.get("ln_typ") == "KLN" and ln.get("sl_zuordnung") == sl1_key
                and not ln.get("nachtermin_von")]
    sl2_list = [ln for ln in lns if ln.get("ln_typ") == "KLN" and ln.get("sl_zuordnung") == sl2_key
                and not ln.get("nachtermin_von")]

    kln_weights_sl1 = berechnung.get_kln_weights(data, sl1_key)
    kln_weights_sl2 = berechnung.get_kln_weights(data, sl2_key)

    sl_noten_actual = data.get("sl_noten_actual") or {}
    verhalten_noten = data.get("verhalten_noten") or {}
    mitarbeit_noten = data.get("mitarbeit_noten") or {}
    # For HJ2: propose HJ1 Verhaltensnote as default
    verhalten_hj1 = verhalten_noten if hj_key == "HJ2" else {}

    students = _students_active_in_hj(data.get("stammdaten", []), hj_key)
    rows = []
    for s in students:
        name = f"{s['nachname']}, {s['vorname']}"

        gln_cols = [_note_col(ln, name, lns) for ln in gln_list]
        sl1_cols = [_note_col(ln, name, lns) for ln in sl1_list]
        sl2_cols = [_note_col(ln, name, lns) for ln in sl2_list]

        kln_mean_sl1 = berechnung.kln_mean_for_sl(name, sl1_key, lns, kln_weights_sl1)
        kln_mean_sl2 = berechnung.kln_mean_for_sl(name, sl2_key, lns, kln_weights_sl2)

        mdl1, mdl1_status = berechnung.mdl_for(data, name, sl1_key)
        mdl2, mdl2_status = berechnung.mdl_for(data, name, sl2_key)

        sl1_note_raw = berechnung.sl_note_for(data, name, sl1_key)
        sl2_note_raw = berechnung.sl_note_for(data, name, sl2_key)

        # Prefer manually confirmed SL note (sl_noten_actual) over computed
        sl1_actual = sl_noten_actual.get(name, {}).get(sl1_key)
        sl2_actual = sl_noten_actual.get(name, {}).get(sl2_key)
        # Display: only show when manually confirmed
        sl1_note_15 = sl1_actual
        sl2_note_15 = sl2_actual
        # Effective note for downstream calcs: actual if set, else computed
        sl1_eff = sl1_actual if sl1_actual is not None else berechnung.round_note15(sl1_note_raw)
        sl2_eff = sl2_actual if sl2_actual is not None else berechnung.round_note15(sl2_note_raw)

        # SL-Mittel as used in the HJ-Vorschlag: confirmed SL note, else unrounded proposal
        sl_mittel_raw = berechnung.compute_sl_mittel(
            sl1_actual if sl1_actual is not None else sl1_note_raw,
            sl2_actual if sl2_actual is not None else sl2_note_raw)
        sl_mittel_15 = berechnung.round_note15(sl_mittel_raw)
        sl_mittel = round(sl_mittel_raw, 1) if sl_mittel_raw is not None else None

        hj_vorschlag_raw = berechnung.hj_vorschlag_for(data, name, hj_key)
        hj_vorschlag = berechnung.round_note15(hj_vorschlag_raw)
        hj_actual = hj_noten.get(name, {}).get(hj_key)

        # Verhaltens- and Mitarbeitsnoten (1-6 scale)
        verhalten = verhalten_noten.get(name, {}).get(hj_key)
        mitarbeit = mitarbeit_noten.get(name, {}).get(hj_key)
        verhaltens_proposal = verhalten_hj1.get(name, {}).get("HJ1") if hj_key == "HJ2" else None
        # Mitarbeit proposal: mean of stored mdl notes → convert to 6-point scale
        mitarbeit_proposal = None
        mdl_vals = [v for v in (mdl1, mdl2) if v is not None]
        if mdl_vals:
            mdl_mean_15 = round(sum(mdl_vals) / len(mdl_vals))
            mitarbeit_proposal = S.NOTE_15_TO_6.get(max(0, min(15, mdl_mean_15)), 6)

        rows.append({
            "name": name,
            "gln_cols": gln_cols,
            "sl1_cols": sl1_cols,
            "sl2_cols": sl2_cols,
            "kln_mean_sl1": round(kln_mean_sl1, 2) if kln_mean_sl1 is not None else None,
            "kln_mean_sl2": round(kln_mean_sl2, 2) if kln_mean_sl2 is not None else None,
            "mdl1": mdl1,
            "mdl2": mdl2,
            "mdl1_status": mdl1_status,
            "mdl2_status": mdl2_status,
            "sl1_actual": sl1_actual,
            "sl2_actual": sl2_actual,
            "sl1_eff": sl1_eff,
            "sl2_eff": sl2_eff,
            "sl1_note_15": sl1_note_15,
            "sl2_note_15": sl2_note_15,
            "sl_mittel_15": sl_mittel_15,
            "sl_mittel": sl_mittel,
            "hj_vorschlag_raw": hj_vorschlag_raw,
            "hj_vorschlag": hj_vorschlag,
            "hj_actual": hj_actual,
            "verhalten": verhalten,
            "mitarbeit": mitarbeit,
            "verhaltens_proposal": verhaltens_proposal,
            "mitarbeit_proposal": mitarbeit_proposal,
        })

    return render_template(
        "grades/uebersicht.html",
        hj=hj,
        hj_key=hj_key,
        sl1_key=sl1_key,
        sl2_key=sl2_key,
        gln_list=gln_list,
        sl1_list=sl1_list,
        sl2_list=sl2_list,
        rows=rows,
        gewichtung=gw,
        gw_model=gewichtung_ui.build_model(data),
        note15_to6=S.NOTE_15_TO_6,
        rot_schwelle=_rot_schwelle(data),
    )


@grades_bp.route("/api/hj-speichern", methods=["POST"])
@login_required
def hj_speichern():
    """Save HJ data for all students (actual HJ note, behavior, participation).

    Mündliche Noten are entered on the SL pages only, weights via /api/gewichtung/speichern.
    """
    data = _require_gradebook()
    payload = request.get_json(force=True, silent=True)
    if not payload:
        return {"ok": False, "error": "Invalid payload"}, 400
    hj_key = payload.get("hj")
    if hj_key not in ("HJ1", "HJ2"):
        return {"ok": False, "error": "Invalid hj"}, 400

    hj_noten = data.setdefault("hj_noten", {})
    verhalten_noten = data.setdefault("verhalten_noten", {})
    mitarbeit_noten = data.setdefault("mitarbeit_noten", {})

    try:
        for item in payload.get("schueler", []):
            name = item.get("name")
            if not name:
                continue
            hj_noten.setdefault(name, {})[hj_key] = _int_note(item.get("hj_actual"))
            verhalten_noten.setdefault(name, {})[hj_key] = _int_note(item.get("verhalten"), 1, 6)
            mitarbeit_noten.setdefault(name, {})[hj_key] = _int_note(item.get("mitarbeit"), 1, 6)
    except (TypeError, ValueError) as exc:
        return {"ok": False, "error": str(exc)}, 400

    _save_gradebook(data)
    return {"ok": True}


@grades_bp.route("/api/gewichtung/speichern", methods=["POST"])
@login_required
def gewichtung_speichern():
    """Merge any subset of weights (class weights and per-LN weights)."""
    data = _require_gradebook()
    payload = request.get_json(force=True, silent=True)
    if not isinstance(payload, dict):
        return {"ok": False, "error": "Invalid payload"}, 400
    try:
        gewichtung_ui.apply_payload(data, payload)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}, 400
    _save_gradebook(data)
    return {"ok": True}


@grades_bp.route("/api/kln-gewichte/speichern", methods=["POST"])
@login_required
def kln_gewichte_speichern_compat():
    """Compatibility for pages opened before v1.2 (old SL page script)."""
    data = _require_gradebook()
    payload = request.get_json(force=True, silent=True)
    if not isinstance(payload, dict) or payload.get("sl_key") not in berechnung.SL_KEYS:
        return {"ok": False, "error": "Invalid payload"}, 400
    try:
        gewichtung_ui.apply_payload(data, {
            "gewichtung": {k: payload.get(k) for k in ("sl_kln_pct", "sl_mdl_pct")},
            "kln_weights": {payload["sl_key"]: payload.get("kln_weights") or {}},
        })
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}, 400
    _save_gradebook(data)
    return {"ok": True}


# ── Notenberechnung (alle Gewichte auf einen Blick) ───────────────────────────

@grades_bp.route("/notenberechnung")
@login_required
def notenberechnung():
    data = _require_gradebook()
    if data.get("modus") == "kurs":
        flash("Im Kurs-Modus wird die Gewichtung in den Einstellungen festgelegt.", "info")
        return redirect(url_for("grades.einstellungen"))
    return render_template("grades/notenberechnung.html", data=data,
                           model=gewichtung_ui.build_model(data))


# ── HJ-Notenübersicht drucken ─────────────────────────────────────────────────

@grades_bp.route("/uebersicht/<hj>/drucken")
@login_required
def hj_druck(hj):
    if hj not in ("hj1", "hj2"):
        abort(404)
    data = _require_gradebook()
    lns = data.get("leistungsnachweise", [])
    mdl_noten = data.get("mdl_noten") or {}
    hj_noten = data.get("hj_noten") or {}
    sl_noten_actual = data.get("sl_noten_actual") or {}
    gw = berechnung.get_gewichtung(data)

    hj_key = "HJ1" if hj == "hj1" else "HJ2"
    sl1_key, sl2_key = ("SL1", "SL2") if hj_key == "HJ1" else ("SL3", "SL4")
    hj_label = "Halbjahr 1" if hj == "hj1" else "Halbjahr 2"

    gln_list = [ln for ln in lns if ln.get("ln_typ") == "GLN" and ln.get("hj") == hj_key
                and not ln.get("nachtermin_von")]
    sl1_list = [ln for ln in lns if ln.get("ln_typ") == "KLN" and ln.get("sl_zuordnung") == sl1_key
                and not ln.get("nachtermin_von")]
    sl2_list = [ln for ln in lns if ln.get("ln_typ") == "KLN" and ln.get("sl_zuordnung") == sl2_key
                and not ln.get("nachtermin_von")]

    kln_weights_sl1 = berechnung.get_kln_weights(data, sl1_key)
    kln_weights_sl2 = berechnung.get_kln_weights(data, sl2_key)

    students = _students_active_in_hj(data.get("stammdaten", []), hj_key)
    rows = []
    for s in students:
        name = f"{s['nachname']}, {s['vorname']}"
        sl1_cols = [_note_col(ln, name, lns) for ln in sl1_list]
        sl2_cols = [_note_col(ln, name, lns) for ln in sl2_list]
        gln_cols = [_note_col(ln, name, lns) for ln in gln_list]

        kln_mean_sl1 = berechnung.kln_mean_for_sl(name, sl1_key, lns, kln_weights_sl1)
        kln_mean_sl2 = berechnung.kln_mean_for_sl(name, sl2_key, lns, kln_weights_sl2)
        mdl1 = berechnung.round_note15(berechnung.mdl_for(data, name, sl1_key)[0])
        mdl2 = berechnung.round_note15(berechnung.mdl_for(data, name, sl2_key)[0])

        # Prefer saved actual SL note; fall back to computed
        sl1_act = sl_noten_actual.get(name, {}).get(sl1_key)
        sl2_act = sl_noten_actual.get(name, {}).get(sl2_key)

        rows.append({
            "name": name,
            "sl1_cols": sl1_cols,
            "sl2_cols": sl2_cols,
            "gln_cols": gln_cols,
            "kln_mean_sl1": round(kln_mean_sl1, 1) if kln_mean_sl1 is not None else None,
            "kln_mean_sl2": round(kln_mean_sl2, 1) if kln_mean_sl2 is not None else None,
            "mdl1": mdl1,
            "mdl2": mdl2,
            "sl1_actual": sl1_act,
            "sl2_actual": sl2_act,
            "hj_actual": hj_noten.get(name, {}).get(hj_key),
        })

    return render_template(
        "grades/hj_druck.html",
        hj_label=hj_label,
        sl1_key=sl1_key,
        sl2_key=sl2_key,
        sl1_list=sl1_list,
        sl2_list=sl2_list,
        gln_list=gln_list,
        show_kln1_mean=len(sl1_list) >= 2,
        show_kln2_mean=len(sl2_list) >= 2,
        rows=rows,
        klasse=data.get("klasse", ""),
        rot_schwelle=_rot_schwelle(data),
        now=datetime.now().strftime("%d.%m.%Y"),
    )


# ── Schuljahres-Übersicht ─────────────────────────────────────────────────────

@grades_bp.route("/uebersicht/schuljahr")
@login_required
def schuljahr_uebersicht():
    data = _require_gradebook()
    lns = data.get("leistungsnachweise", [])
    mdl_noten = data.get("mdl_noten") or {}
    hj_noten = data.get("hj_noten") or {}
    verhalten_noten = data.get("verhalten_noten") or {}
    mitarbeit_noten = data.get("mitarbeit_noten") or {}
    sl_noten_actual = data.get("sl_noten_actual") or {}
    sj_noten_actual = data.get("schuljahr_noten_actual") or {}
    gw = berechnung.get_gewichtung(data)
    gln_hj1_list = [ln for ln in lns if ln.get("ln_typ") == "GLN" and ln.get("hj") == "HJ1"
                    and not ln.get("nachtermin_von")]
    gln_hj2_list = [ln for ln in lns if ln.get("ln_typ") == "GLN" and ln.get("hj") == "HJ2"
                    and not ln.get("nachtermin_von")]
    students = [
        s for s in data.get("stammdaten", [])
        if berechnung.student_active_in_hj(s, "HJ1") or berechnung.student_active_in_hj(s, "HJ2")
    ]

    def _sl_display(name, sl_key):
        """Return (note_15, is_actual) – prefer saved actual over computed."""
        act = sl_noten_actual.get(name, {}).get(sl_key)
        if act is not None:
            return act, True
        computed = berechnung.round_note15(berechnung.sl_note_for(data, name, sl_key))
        return computed, False

    rows = []
    for s in students:
        name = f"{s['nachname']}, {s['vorname']}"
        aufnahme_ab_hj = s.get("aufnahme_ab_hj")
        vorherige_noten = s.get("aufnahme_vorherige_noten") or {}
        is_aufnahme_hj2 = aufnahme_ab_hj == "HJ2"
        is_abgaenger_hj1 = (
            berechnung.student_active_in_hj(s, "HJ1")
            and not berechnung.student_active_in_hj(s, "HJ2")
        )

        gln_hj1_cols = [_note_col(ln, name, lns) for ln in gln_hj1_list]
        sl1, sl1_actual = _sl_display(name, "SL1")
        sl2, sl2_actual = _sl_display(name, "SL2")
        hj1 = hj_noten.get(name, {}).get("HJ1")

        gln_hj2_cols = [_note_col(ln, name, lns) for ln in gln_hj2_list]
        sl3, sl3_actual = _sl_display(name, "SL3")
        sl4, sl4_actual = _sl_display(name, "SL4")
        hj2 = hj_noten.get(name, {}).get("HJ2")

        sj_vorschlag_raw = berechnung.compute_schuljahr_note_klasse(
            name, hj_noten, aufnahme_ab_hj, vorherige_noten, gw)
        sj_vorschlag = berechnung.round_note15(sj_vorschlag_raw)
        sj_actual = sj_noten_actual.get(name)

        sl1_act = sl_noten_actual.get(name, {}).get("SL1")
        sl2_act = sl_noten_actual.get(name, {}).get("SL2")
        sl3_act = sl_noten_actual.get(name, {}).get("SL3")
        sl4_act = sl_noten_actual.get(name, {}).get("SL4")

        _gln_notes_export = [
            c.get("note_15")
            for c in gln_hj2_cols
            if c.get("note_15") is not None and not c.get("ignoriert")
        ][:3]

        _verh_hj2 = verhalten_noten.get(name, {}).get("HJ2")
        _verh_hj1 = verhalten_noten.get(name, {}).get("HJ1")
        _mit_hj2 = mitarbeit_noten.get(name, {}).get("HJ2")
        _mit_hj1 = mitarbeit_noten.get(name, {}).get("HJ1")

        rows.append({
            "name": name,
            "aufnahme_ab_hj": aufnahme_ab_hj,
            "is_aufnahme_hj2": is_aufnahme_hj2,
            "is_abgaenger_hj1": is_abgaenger_hj1,
            "vorherige_hj1": vorherige_noten.get("HJ1"),
            "gln_hj1_cols": gln_hj1_cols,
            "sl1": sl1, "sl1_actual": sl1_actual,
            "sl2": sl2, "sl2_actual": sl2_actual,
            "hj1": hj1,
            "gln_hj2_cols": gln_hj2_cols,
            "sl3": sl3, "sl3_actual": sl3_actual,
            "sl4": sl4, "sl4_actual": sl4_actual,
            "hj2": hj2,
            "sj_vorschlag_raw": sj_vorschlag_raw,
            "sj_vorschlag": sj_vorschlag,
            "sj_actual": sj_actual,
            "sl1_act":   sl1_act,
            "sl2_act":   sl2_act,
            "sl3_act":   sl3_act,
            "sl4_act":   sl4_act,
            "gln_notes_export": _gln_notes_export,
            "verhalten_hj2": _verh_hj2,
            "verhalten_hj1": _verh_hj1,
            "mitarbeit_hj2": _mit_hj2,
            "mitarbeit_hj1": _mit_hj1,
        })

    return render_template(
        "grades/schuljahr.html",
        gw_model=gewichtung_ui.build_model(data),
        rows=rows,
        gln_hj1_list=gln_hj1_list,
        gln_hj2_list=gln_hj2_list,
        note15_to6=S.NOTE_15_TO_6,
        rot_schwelle=_rot_schwelle(data),
    )


@grades_bp.route("/api/schuljahr-speichern", methods=["POST"])
@login_required
def schuljahr_speichern():
    data = _require_gradebook()
    payload = request.get_json(force=True, silent=True)
    if not payload:
        return {"ok": False, "error": "Invalid payload"}, 400
    sj_actual = data.setdefault("schuljahr_noten_actual", {})
    for item in payload.get("schueler", []):
        name = item.get("name")
        note = item.get("sj_actual")
        if name:
            sj_actual[name] = int(note) if note is not None else None
    _save_gradebook(data)
    return {"ok": True}


# ── Schuljahres-Notenübersicht drucken ────────────────────────────────────────

@grades_bp.route("/uebersicht/schuljahr/drucken")
@login_required
def schuljahr_druck():
    data = _require_gradebook()
    lns = data.get("leistungsnachweise", [])
    mdl_noten = data.get("mdl_noten") or {}
    hj_noten = data.get("hj_noten") or {}
    sl_noten_actual = data.get("sl_noten_actual") or {}
    sj_noten_actual = data.get("schuljahr_noten_actual") or {}
    gw = berechnung.get_gewichtung(data)

    def _sl_list(sl_key):
        return [ln for ln in lns
                if ln.get("ln_typ") == "KLN" and ln.get("sl_zuordnung") == sl_key
                and not ln.get("nachtermin_von")]

    def _gln_list(hj_key):
        return [ln for ln in lns if ln.get("ln_typ") == "GLN" and ln.get("hj") == hj_key
                and not ln.get("nachtermin_von")]

    sl1_list = _sl_list("SL1"); sl2_list = _sl_list("SL2")
    sl3_list = _sl_list("SL3"); sl4_list = _sl_list("SL4")
    gln_hj1_list = _gln_list("HJ1")
    gln_hj2_list = _gln_list("HJ2")

    students = [
        s for s in data.get("stammdaten", [])
        if berechnung.student_active_in_hj(s, "HJ1") or berechnung.student_active_in_hj(s, "HJ2")
    ]
    rows = []
    for s in students:
        name = f"{s['nachname']}, {s['vorname']}"

        def _sl_act(sl_key):
            act = sl_noten_actual.get(name, {}).get(sl_key)
            if act is not None:
                return act
            return berechnung.round_note15(berechnung.sl_note_for(data, name, sl_key))

        def _kln_mean(sl_key):
            return berechnung.kln_mean_for_sl(name, sl_key, lns,
                                              berechnung.get_kln_weights(data, sl_key))

        def _mdl(sl_key):
            return berechnung.round_note15(berechnung.mdl_for(data, name, sl_key)[0])

        kln_mean_sl1 = _kln_mean("SL1")
        kln_mean_sl2 = _kln_mean("SL2")
        kln_mean_sl3 = _kln_mean("SL3")
        kln_mean_sl4 = _kln_mean("SL4")

        gln_hj1_cols = [_note_col(ln, name, lns) for ln in gln_hj1_list]
        gln_hj2_cols = [_note_col(ln, name, lns) for ln in gln_hj2_list]

        rows.append({
            "name": name,
            "kln_mean_sl1": round(kln_mean_sl1, 1) if kln_mean_sl1 is not None else None,
            "kln_mean_sl2": round(kln_mean_sl2, 1) if kln_mean_sl2 is not None else None,
            "kln_mean_sl3": round(kln_mean_sl3, 1) if kln_mean_sl3 is not None else None,
            "kln_mean_sl4": round(kln_mean_sl4, 1) if kln_mean_sl4 is not None else None,
            "mdl1": _mdl("SL1"),
            "mdl2": _mdl("SL2"),
            "mdl3": _mdl("SL3"),
            "mdl4": _mdl("SL4"),
            "sl1": _sl_act("SL1"), "sl2": _sl_act("SL2"),
            "sl3": _sl_act("SL3"), "sl4": _sl_act("SL4"),
            "gln_hj1_cols": gln_hj1_cols,
            "gln_hj2_cols": gln_hj2_cols,
            "hj1": hj_noten.get(name, {}).get("HJ1"),
            "hj2": hj_noten.get(name, {}).get("HJ2"),
            "sj_actual": sj_noten_actual.get(name),
            "sj_vorschlag": berechnung.round_note15(
                berechnung.compute_schuljahr_note_klasse(
                    name, hj_noten, s.get("aufnahme_ab_hj"),
                    s.get("aufnahme_vorherige_noten") or {}, gw)),
        })

    return render_template(
        "grades/schuljahr_druck.html",
        rows=rows,
        sl1_list=sl1_list, sl2_list=sl2_list,
        sl3_list=sl3_list, sl4_list=sl4_list,
        gln_hj1_list=gln_hj1_list,
        gln_hj2_list=gln_hj2_list,
        klasse=data.get("klasse", ""),
        rot_schwelle=_rot_schwelle(data),
        now=datetime.now().strftime("%d.%m.%Y"),
    )


# ── Export ────────────────────────────────────────────────────────────────────

def _gradebook_export_filename(data: dict) -> str:
    """Build the standard xlsx filename for a single class/course."""
    klasse = data.get("klasse", "Klasse") or "Klasse"
    schuljahr = data.get("schuljahr", "") or schuljahr_from_date()
    # For Kurs mode with a time span, combine e.g. "2526"+"2627" → "2527"
    schuljahr_bis = data.get("schuljahr_bis", "")
    if data.get("modus") == "kurs" and schuljahr_bis and len(schuljahr) == 4 and len(schuljahr_bis) == 4:
        schuljahr = schuljahr[:2] + schuljahr_bis[2:]
    # Strip characters that are unsafe in filenames / Zip entry names.
    safe_klasse = "".join(c for c in klasse if c not in '\\/:*?"<>|').strip() or "Klasse"
    return f"Noten_{safe_klasse}_{schuljahr}.xlsx"


def _build_zip_export(books: list[dict], password: str | None) -> bytes:
    """Bundle every open class as its own (optionally encrypted) xlsx inside one
    Zip archive. The Zip container itself is never password-protected."""
    buf = io.BytesIO()
    used_names: set[str] = set()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for book in books:
            xlsx_bytes = build_gradebook(book, password=password)
            name = _gradebook_export_filename(book)
            if name in used_names:
                base, ext = name.rsplit(".", 1)
                n = 2
                while f"{base}_{n}.{ext}" in used_names:
                    n += 1
                name = f"{base}_{n}.{ext}"
            used_names.add(name)
            zf.writestr(name, xlsx_bytes)
    return buf.getvalue()


def _with_zugang(books: list[dict], password: str | None) -> list[dict]:
    """Copies of *books* carrying the access token for "Anmelden mit Notendatei".

    Only for password-protected exports: in an unencrypted file the token could
    be used by anyone who gets hold of the file.
    """
    key = current_app.config.get("FILE_LOGIN_KEY")
    if not key or not password or not current_user.is_approved:
        return books
    token = dateilogin.make_token(current_user, key)
    return [{**b, "_zugang": token} for b in books]


@grades_bp.route("/export/excel", methods=["GET", "POST"])
@login_required
def export_excel():
    _require_gradebook()  # ensures at least one class is open
    books = _get_gradebooks()
    zugang_aktiv = bool(current_app.config.get("FILE_LOGIN_KEY"))
    form = ExportForm()
    if request.method == "GET":
        # Pre-fill with the password the active file was loaded/exported with.
        form.password.data = session.get(_SOURCE_PW_KEY) or ""
    if form.validate_on_submit():
        password = form.password.data or None
        export_books = _with_zugang(books, password)
        try:
            if len(books) > 1:
                file_bytes = _build_zip_export(export_books, password)
                filename = f"Noten_Sammlung_{datetime.now().strftime('%Y%m%d')}.zip"
                mimetype = "application/zip"
            else:
                file_bytes = build_gradebook(export_books[0], password=password)
                filename = _gradebook_export_filename(books[0])
                mimetype = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        except Exception as e:
            flash(f"Fehler beim Export: {e}", "danger")
            return render_template("grades/export.html", form=form, n_classes=len(books),
                                   zugang_aktiv=zugang_aktiv)
        _set_source_password(password)
        return send_file(
            io.BytesIO(file_bytes),
            download_name=filename,
            as_attachment=True,
            mimetype=mimetype,
        )
    return render_template("grades/export.html", form=form, n_classes=len(books),
                           zugang_aktiv=zugang_aktiv)


# ── Server-Ablage (nur Notfallserver, Admins) ─────────────────────────────────

def _ablage_required() -> int:
    if not ablage.verfuegbar():
        abort(404)
    return int(current_user.id)


@grades_bp.route("/ablage")
@login_required
def ablage_seite():
    uid = _ablage_required()
    books = _get_gradebooks()
    return render_template(
        "grades/ablage.html",
        versionen=ablage.versionen(uid),
        n_offen=len(books),
        autospeichern=bool(session.get(ablage.PW_KEY)),
        ungespeichert=ablage.ungespeichert(uid, books),
        pw_vorschlag=session.get(ablage.PW_KEY) or session.get(_SOURCE_PW_KEY) or "",
        verzoegerung=int(ablage.VERZOEGERUNG),
    )


@grades_bp.route("/ablage/oeffnen", methods=["POST"])
@login_required
def ablage_oeffnen():
    uid = _ablage_required()
    password = request.form.get("password") or ""
    datei = request.form.get("datei") or None
    if not password:
        flash("Bitte das Passwort der gespeicherten Sammlung eingeben.", "warning")
        return redirect(url_for("grades.ablage_seite"))
    # Noch nicht geschriebene Änderungen der bisher offenen Sammlung zuerst sichern
    ablage.sofort(uid)
    try:
        books = _load_zip_gradebooks(ablage.lesen(uid, datei), password)
    except FileNotFoundError as e:
        flash(str(e), "danger")
        return redirect(url_for("grades.ablage_seite"))
    except ExcelReadError as e:
        flash(f"Öffnen fehlgeschlagen – Passwort falsch? ({e})", "danger")
        return redirect(url_for("grades.ablage_seite"))
    _replace_all_gradebooks(books)
    _set_source_password(password)
    session[ablage.PW_KEY] = password
    ablage.als_gespeichert_merken(uid, ablage.pruefsumme(_get_gradebooks()))
    flash(f"Sammlung geöffnet ({len(books)} Klasse(n)). Änderungen werden automatisch auf dem Server gespeichert.",
          "success")
    return redirect(url_for("grades.index"))


@grades_bp.route("/ablage/speichern", methods=["POST"])
@login_required
def ablage_speichern():
    uid = _ablage_required()
    books = _get_gradebooks()
    password = request.form.get("password") or ""
    if not books:
        flash("Es ist keine Klasse geöffnet.", "warning")
        return redirect(url_for("grades.ablage_seite"))
    if len(password) < 4:
        flash("Bitte ein Passwort mit mindestens 4 Zeichen angeben – unverschlüsselt wird nicht gespeichert.",
              "warning")
        return redirect(url_for("grades.ablage_seite"))
    try:
        name = ablage.speichern(uid, books, password)
    except Exception as e:  # noqa: BLE001
        flash(f"Speichern fehlgeschlagen: {e}", "danger")
        return redirect(url_for("grades.ablage_seite"))
    session[ablage.PW_KEY] = password
    _set_source_password(password)
    flash(f"Auf dem Server gespeichert ({name}). Weitere Änderungen werden automatisch gespeichert.", "success")
    weiter = request.form.get("weiter") or ""
    if not weiter.startswith("/") or weiter.startswith("//"):
        weiter = url_for("grades.ablage_seite")
    return redirect(weiter)


# ── Klasseneinstellungen ──────────────────────────────────────────────────────

@grades_bp.route("/einstellungen", methods=["GET", "POST"])
@login_required
def einstellungen():
    data = _require_gradebook()
    kgw = berechnung.get_kurs_gewichtung(data)
    modus = data.get("modus", "klasse")
    kurs_typ = data.get("kurs_typ", "GK")
    raw_stunden = data.get("kurs_stunden", 4)
    # LK always has 5 Stunden; clamp display to 4 since form only has 2/3/4
    stunden_display = str(min(int(raw_stunden), 4)) if raw_stunden else "4"
    form = KlassenEinstellungenForm(
        modus=modus,
        klasse=data.get("klasse", ""),
        fach=data.get("fach", ""),
        schuljahr=_schuljahr_start_input(data.get("schuljahr", schuljahr_from_date())),
        kurs_typ=kurs_typ,
        kurs_stunden=stunden_display,
        kurs_gln_pct=kgw["hj_gln_pct"],
        kurs_mdl_pct=kgw["hj_mdl_pct"],
    )
    if form.validate_on_submit():
        data["modus"] = form.modus.data
        data["klasse"] = form.klasse.data.strip()
        data["fach"] = form.fach.data.strip()
        sj, sj_bis = _normalize_schuljahr_from_start(form.schuljahr.data, form.modus.data)
        data["schuljahr"] = sj
        data["schuljahr_bis"] = sj_bis

        new_kurs_typ = form.kurs_typ.data
        new_stunden = int(form.kurs_stunden.data)
        # LK always gets 5 Stunden regardless of form selection
        if new_kurs_typ == "LK":
            new_stunden = 5
        data["kurs_typ"] = new_kurs_typ
        data["kurs_stunden"] = new_stunden

        data["kurs_gewichtung"] = {
            "hj_gln_pct": form.kurs_gln_pct.data if form.kurs_gln_pct.data is not None else 70.0,
            "hj_mdl_pct": form.kurs_mdl_pct.data if form.kurs_mdl_pct.data is not None else 30.0,
        }
        _save_gradebook(data)
        flash("Einstellungen gespeichert.", "success")
        return redirect(url_for("grades.einstellungen"))
    return render_template("grades/einstellungen.html", form=form, data=data)


@grades_bp.route("/export/pdf/<pdf_type>")
@login_required
def export_pdf(pdf_type):
    data = _require_gradebook()
    if pdf_type not in ("klasse", "schueler"):
        abort(404)
    try:
        pdf_bytes = generate_pdf(data, pdf_type)
    except Exception as e:
        flash(f"Fehler beim PDF-Export: {e}", "danger")
        return redirect(url_for("grades.index"))
    filename = "Klassenliste.pdf" if pdf_type == "klasse" else "Notenblatt.pdf"
    return send_file(
        io.BytesIO(pdf_bytes),
        download_name=filename,
        as_attachment=True,
        mimetype="application/pdf",
    )


# ── LN-Notenzettel drucken ────────────────────────────────────────────────────

@grades_bp.route("/ln/<int:ln_idx>/zettel-drucken", methods=["POST"])
@login_required
def ln_zettel_drucken(ln_idx):
    data = _require_gradebook()
    if ln_idx >= len(data["leistungsnachweise"]):
        abort(404)
    ln = data["leistungsnachweise"][ln_idx]

    layout = request.form.get("layout", 1, type=int)
    if layout not in (1, 2, 4):
        layout = 1
    orientation = request.form.get("orientation", "portrait")
    if orientation not in ("portrait", "landscape"):
        orientation = "portrait"

    selected = request.form.getlist("student")
    # Filter to students actually in this LN (security: ignore unknown names)
    all_names = {s["name"] for s in ln.get("schueler", [])}
    if not selected:
        selected = list(all_names)
    else:
        selected = [n for n in selected if n in all_names]

    # Build teacher display name
    lehrkraft_parts = []
    if current_user.lehrer_vorname:
        lehrkraft_parts.append(current_user.lehrer_vorname)
    if current_user.lehrer_nachname:
        lehrkraft_parts.append(current_user.lehrer_nachname)
    if not lehrkraft_parts:
        lehrkraft_parts.append(current_user.username)
    lehrkraft = " ".join(lehrkraft_parts)

    # Format datum for display
    datum_raw = ln.get("datum") or ""
    if datum_raw:
        parts = datum_raw.split("-")
        if len(parts) == 3:
            datum_display = f"{parts[2]}.{parts[1]}.{parts[0]}"
        else:
            datum_display = datum_raw
    else:
        datum_display = ""

    klasse_safe = "".join(c for c in data.get("klasse", "Klasse") if c.isalnum() or c in "-_")
    ln_safe = "".join(c for c in ln.get("name", "LN") if c.isalnum() or c in "-_")

    if ln.get("ln_typ") == S.LN_TYP_ABT:
        # ABT: generate per-student ABT slips
        from app.pdf.generator import generate_abt_zettel_pdf
        # Ensure aufgaben_tree exists
        if "aufgaben_tree" not in ln:
            ln["aufgaben_tree"] = flat_to_tree(ln.get("aufgaben", []))
            _save_gradebook(data)
        schueler_data = []
        for s in ln.get("schueler", []):
            if s["name"] not in selected:
                continue
            schueler_data.append({
                "name":     s["name"],
                "kuerzel":  s.get("kuerzel", ""),
                "punkte":   s.get("punkte", []),
                "note_15":  s.get("note_15"),
                "note_6":   s.get("note_6"),
                "ignoriert": False,
            })
        try:
            pdf_bytes = generate_abt_zettel_pdf(
                klasse=data.get("klasse", ""),
                fach=data.get("fach", ""),
                lehrkraft=lehrkraft,
                ln_name=ln.get("name", ""),
                thema=ln.get("thema", ""),
                datum=datum_display,
                aufgaben_tree=ln["aufgaben_tree"],
                schueler=schueler_data,
                layout=layout,
                orientation=orientation,
            )
        except RuntimeError as exc:
            flash(str(exc), "danger")
            return redirect(url_for("grades.ln_detail", ln_idx=ln_idx))
        filename = f"ABT-Zettel_{ln_safe}_{klasse_safe}.pdf"
        return send_file(
            io.BytesIO(pdf_bytes),
            mimetype="application/pdf",
            as_attachment=False,
            download_name=filename,
        )

    # Non-ABT: standard LN feedback slips
    schueler_data = []
    for s in ln.get("schueler", []):
        if s["name"] not in selected:
            continue
        schueler_data.append({
            "name": s["name"],
            "punkte": s.get("punkte", []),
            "note_15": s.get("note_15"),
            "note_6": s.get("note_6"),
            "ignoriert": bool(s.get("ignoriert", False)),
        })

    try:
        pdf_bytes = generate_ln_zettel_pdf(
            klasse=data.get("klasse", ""),
            fach=data.get("fach", ""),
            lehrkraft=lehrkraft,
            ln_name=ln.get("name", ""),
            thema=ln.get("thema", ""),
            datum=datum_display,
            aufgaben=ln.get("aufgaben", []),
            schueler=schueler_data,
            layout=layout,
        )
    except RuntimeError as exc:
        flash(str(exc), "danger")
        return redirect(url_for("grades.ln_detail", ln_idx=ln_idx))

    filename = f"LN-Notenzettel_{ln_safe}_{klasse_safe}.pdf"
    return send_file(
        io.BytesIO(pdf_bytes),
        mimetype="application/pdf",
        as_attachment=False,
        download_name=filename,
    )


# ln_abitur_drucken removed – ABT slips now handled by ln_zettel_drucken


# ── Statistik API (JSON für Chart.js) ────────────────────────────────────────

@grades_bp.route("/api/statistik/<int:ln_idx>")
@login_required
def statistik_json(ln_idx):
    data = _require_gradebook()
    if ln_idx >= len(data["leistungsnachweise"]):
        abort(404)
    ln = data["leistungsnachweise"][ln_idx]

    # Note distribution 0-15 (split into normal + ignored)
    dist15 = {i: 0 for i in range(16)}
    dist15_ign = {i: 0 for i in range(16)}
    dist6 = {i: 0 for i in range(1, 7)}
    dist6_ign = {i: 0 for i in range(1, 7)}
    afb_punkte = {"I": 0, "II": 0, "III": 0}
    afb_count  = {"I": 0, "II": 0, "III": 0}

    for s in ln.get("schueler", []):
        note15 = s.get("note_15")
        note6  = s.get("note_6")
        ign    = bool(s.get("ignoriert"))

        if note15 is not None:
            n = int(note15)
            if ign:
                dist15_ign[n] = dist15_ign.get(n, 0) + 1
            else:
                dist15[n] = dist15.get(n, 0) + 1

        if note6 is not None:
            n6 = int(note6)
            if ign:
                dist6_ign[n6] = dist6_ign.get(n6, 0) + 1
            else:
                dist6[n6] = dist6.get(n6, 0) + 1

        if not ign:
            # Sum this student's points per AFB
            s_afb = {"I": 0.0, "II": 0.0, "III": 0.0}
            s_afb_has = {"I": False, "II": False, "III": False}
            for t_idx, task in enumerate(ln.get("aufgaben", [])):
                afb = task.get("afb", "")
                if afb in s_afb:
                    p = s["punkte"][t_idx] if t_idx < len(s.get("punkte", [])) else None
                    if p is not None:
                        s_afb[afb] += p
                        s_afb_has[afb] = True
            for afb in afb_punkte:
                if s_afb_has[afb]:
                    afb_punkte[afb] += s_afb[afb]
                    afb_count[afb]  += 1

    # Grades that count via a Nachtermin (students without a counting Haupttermin
    # grade); the client adds them to the Notenspiegel on request.
    nt15 = {i: 0 for i in range(16)}
    nt6 = {i: 0 for i in range(1, 7)}
    hat_nt = False
    if not ln.get("nachtermin_von"):
        lns = data["leistungsnachweise"]
        hat_nt = bool(_nachtermine(data, ln))
        for s in ln.get("schueler", []) if hat_nt else []:
            note, _, nt_nr = berechnung.effective_entry(s["name"], ln, lns)
            if note is not None and nt_nr is not None:
                n = int(note)
                nt15[n] += 1
                nt6[S.NOTE_15_TO_6.get(n, 6)] += 1

    # Average reached points per AFB across students
    for afb in afb_punkte:
        if afb_count[afb] > 0:
            afb_punkte[afb] = round(afb_punkte[afb] / afb_count[afb], 1)

    # Max points per AFB
    afb_max = {"I": 0, "II": 0, "III": 0}
    for task in ln.get("aufgaben", []):
        afb = task.get("afb", "")
        if afb in afb_max:
            afb_max[afb] += task.get("max_punkte", 0)

    return {
        "note_distribution": dist15,
        "note_distribution_ignored": dist15_ign,
        "note_distribution_6": dist6,
        "note_distribution_6_ignored": dist6_ign,
        "hat_nachtermin": hat_nt,
        "nt_distribution": nt15,
        "nt_distribution_6": nt6,
        "afb_punkte": afb_punkte,
        "afb_max": afb_max,
        "aufgaben_statistik": aufgaben_statistik(ln),
        "afb_statistik": afb_statistik(ln),
    }


# ── Kurs-Übersicht ────────────────────────────────────────────────────────────

@grades_bp.route("/kurs/uebersicht/<hj>")
@login_required
def kurs_uebersicht(hj):
    data = _require_gradebook()
    if data.get("modus") != "kurs":
        flash("Diese Seite ist nur im Kurs-Modus verfügbar.", "warning")
        return redirect(url_for("grades.index"))
    if hj not in berechnung.HJ_ORDER:
        abort(404)

    kurs_typ = data.get("kurs_typ", "GK")
    kurs_stunden = int(data.get("kurs_stunden", 4))
    valid_slots = berechnung.valid_gln_slots(kurs_typ, kurs_stunden)

    # Active students in this HJ
    students = [s for s in data.get("stammdaten", [])
                if berechnung.student_active_in_hj(s, hj)]

    lns = data.get("leistungsnachweise", [])
    kgw = berechnung.get_kurs_gewichtung(data)
    mdl_noten_kurs = data.get("mdl_noten_kurs", {})
    hj_noten = data.get("hj_noten", {})

    # Build per-student row
    rows = []
    for s in students:
        name = f"{s['nachname']}, {s['vorname']}"
        gln_notes = {}
        for slot in valid_slots:
            slot_hj = berechnung.gln_slot_to_hj(slot)
            if slot_hj != hj:
                continue
            gln_notes[slot] = _kurs_slot_note(lns, slot, name)
        kn = mdl_noten_kurs.get(name, {})
        _to_int = lambda v: int(v) if v is not None else None
        mdl1 = _to_int(kn.get(f"{hj}_mdl1"))
        mdl2 = _to_int(kn.get(f"{hj}_mdl2"))
        fs_e = int(kn.get(f"{hj}_fs_e") or 0)
        fs_u = int(kn.get(f"{hj}_fs_u") or 0)
        vorschlag_raw = berechnung.compute_hj_vorschlag_kurs(name, hj, lns, mdl_noten_kurs, kgw)
        vorschlag = berechnung.round_note15(vorschlag_raw)
        tatsaechlich = _to_int(hj_noten.get(name, {}).get(hj))
        rows.append({
            "name": name,
            "gln_notes": gln_notes,
            "gln_mean_raw": berechnung.gln_mean_for_hj_kurs(name, hj, lns),
            "mdl1": mdl1,
            "mdl2": mdl2,
            "fs_e": fs_e,
            "fs_u": fs_u,
            "vorschlag_raw": vorschlag_raw,
            "vorschlag": vorschlag,
            "tatsaechlich": tatsaechlich,
        })

    # Only slots for this HJ
    hj_slots = [sl for sl in valid_slots if berechnung.gln_slot_to_hj(sl) == hj]

    return render_template("grades/kurs_uebersicht.html",
                           hj=hj, rows=rows, hj_slots=hj_slots,
                           all_hj=berechnung.HJ_ORDER,
                           kurs_gewichtung=kgw,
                           rot_schwelle=_rot_schwelle(data),
                           data=data)


@grades_bp.route("/api/hj-kurs-speichern", methods=["POST"])
@login_required
def hj_kurs_speichern():
    data = _require_gradebook()
    if data.get("modus") != "kurs":
        return {"ok": False, "error": "Not in Kurs mode"}, 400

    payload = request.get_json(force=True, silent=True)
    if not payload:
        return {"ok": False, "error": "Invalid payload"}, 400

    hj = payload.get("hj")
    if hj not in berechnung.HJ_ORDER:
        return {"ok": False, "error": "Invalid HJ"}, 400

    mdl_noten_kurs = data.setdefault("mdl_noten_kurs", {})
    hj_noten = data.setdefault("hj_noten", {})

    for entry in payload.get("rows", []):
        name = entry.get("name", "")
        if not name:
            continue
        kn = mdl_noten_kurs.setdefault(name, {})
        # Save mündliche Noten (always integers 0-15)
        for key in (f"{hj}_mdl1", f"{hj}_mdl2"):
            val = entry.get(key)
            if val is not None:
                try:
                    kn[key] = int(float(val))
                except (TypeError, ValueError):
                    kn[key] = None
            else:
                kn[key] = None
        # Save Fehlstunden (integer, default 0)
        for key in (f"{hj}_fs_e", f"{hj}_fs_u"):
            val = entry.get(key)
            try:
                kn[key] = max(0, int(float(val))) if val is not None else 0
            except (TypeError, ValueError):
                kn[key] = 0
        # Save tatsächliche HJ-Note (always integer 0-15)
        tats = entry.get("tatsaechlich")
        hn = hj_noten.setdefault(name, {})
        if tats is not None:
            try:
                hn[hj] = int(float(tats))
            except (TypeError, ValueError):
                hn[hj] = None
        else:
            hn[hj] = None

    _save_gradebook(data)
    return {"ok": True}


# ── Korn-Export (Oberstufenkurse) ─────────────────────────────────────────────

@grades_bp.route("/kurs/korn-export/<hj>")
@login_required
def kurs_korn_export(hj):
    import openpyxl
    from flask import make_response

    data = _require_gradebook()
    if data.get("modus") != "kurs":
        abort(400)
    if hj not in berechnung.HJ_ORDER:
        abort(404)

    kurs_typ = data.get("kurs_typ", "GK")
    kurs_stunden = int(data.get("kurs_stunden", 4))
    valid_slots = berechnung.valid_gln_slots(kurs_typ, kurs_stunden)
    hj_slots = [sl for sl in valid_slots if berechnung.gln_slot_to_hj(sl) == hj]

    students = [s for s in data.get("stammdaten", [])
                if berechnung.student_active_in_hj(s, hj)]
    lns           = data.get("leistungsnachweise", [])
    mdl_noten_kurs = data.get("mdl_noten_kurs", {})
    hj_noten      = data.get("hj_noten", {})

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = hj

    # Header
    headers = ["Name", "Note", "FS entschuld.", "FS unentschuld."]
    for i in range(1, len(hj_slots[:2]) + 1):
        headers.append(f"KA{i}")
    ws.append(headers)

    for s in students:
        name = f"{s['nachname']}, {s['vorname']}"
        kn   = mdl_noten_kurs.get(name, {})
        note = hj_noten.get(name, {}).get(hj)
        fs_e = int(kn.get(f"{hj}_fs_e") or 0)
        fs_u = int(kn.get(f"{hj}_fs_u") or 0)
        row  = [name, note, fs_e, fs_u]
        for slot in hj_slots[:2]:
            row.append(_kurs_slot_note(lns, slot, name))
        ws.append(row)

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)

    fach     = data.get("fach", "Noten")
    filename = f"Korn_{fach}_{hj}.xlsx"
    response = make_response(buf.read())
    response.headers["Content-Type"] = (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    response.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


# ── Kurs-Gesamtübersicht (alle HJ) ───────────────────────────────────────────

@grades_bp.route("/kurs/uebersicht/gesamt")
@login_required
def kurs_gesamt_uebersicht():
    data = _require_gradebook()
    if data.get("modus") != "kurs":
        flash("Diese Seite ist nur im Kurs-Modus verfügbar.", "warning")
        return redirect(url_for("grades.index"))

    kurs_typ = data.get("kurs_typ", "GK")
    kurs_stunden = int(data.get("kurs_stunden", 4))
    valid_slots = berechnung.valid_gln_slots(kurs_typ, kurs_stunden)
    lns = data.get("leistungsnachweise", [])
    kgw = berechnung.get_kurs_gewichtung(data)
    mdl_noten_kurs = data.get("mdl_noten_kurs", {})
    hj_noten = data.get("hj_noten", {})

    # Slots per HJ
    hj_slots_map = {
        hj: [sl for sl in valid_slots if berechnung.gln_slot_to_hj(sl) == hj]
        for hj in berechnung.HJ_ORDER
    }

    # ABT LNs (there may be one or none)
    abt_lns = [ln for ln in lns if ln.get("ln_typ") == S.LN_TYP_ABT and not ln.get("nachtermin_von")]

    # All students (including ausgeschieden)
    all_students = data.get("stammdaten", [])
    aktiv = [s for s in all_students if _student_is_currently_active(s)]
    ausgeschieden = [s for s in all_students if _student_is_ausgeschieden(s)]

    def _build_row(s):
        name = f"{s['nachname']}, {s['vorname']}"
        aufnahme_ab_hj = s.get("aufnahme_ab_hj")
        vorherige_noten = s.get("aufnahme_vorherige_noten") or {}
        hj_data = {}
        for hj in berechnung.HJ_ORDER:
            is_before_aufnahme = (
                aufnahme_ab_hj is not None
                and aufnahme_ab_hj in berechnung.HJ_ORDER
                and berechnung.HJ_ORDER.index(hj) < berechnung.HJ_ORDER.index(aufnahme_ab_hj)
            )
            slots = hj_slots_map[hj]
            if is_before_aufnahme:
                gln_notes = {}
                gln_mean = None
                mdl1 = None
                mdl2 = None
                vorschlag_raw = None
                vorschlag = None
                tatsaechlich = None
            else:
                gln_notes = {}
                for slot in slots:
                    gln_notes[slot] = _kurs_slot_note(lns, slot, name)
                gln_vals = [v for v in gln_notes.values() if v is not None]
                gln_mean = round(sum(gln_vals) / len(gln_vals), 1) if gln_vals else None
                kn = mdl_noten_kurs.get(name, {})
                mdl1 = kn.get(f"{hj}_mdl1")
                mdl2 = kn.get(f"{hj}_mdl2")
                vorschlag_raw = berechnung.compute_hj_vorschlag_kurs(name, hj, lns, mdl_noten_kurs, kgw)
                vorschlag = berechnung.round_note15(vorschlag_raw)
                tatsaechlich = hj_noten.get(name, {}).get(hj)
            hj_data[hj] = {
                "gln_notes": gln_notes,
                "gln_mean": gln_mean,
                "mdl1": mdl1,
                "mdl2": mdl2,
                "vorschlag_raw": vorschlag_raw,
                "vorschlag": vorschlag,
                "tatsaechlich": tatsaechlich,
                "is_before_aufnahme": is_before_aufnahme,
                "vorherige_note": vorherige_noten.get(hj) if is_before_aufnahme else None,
            }
        # ABT note (first ABT LN that has this student)
        abt_note = None
        for abt_ln in abt_lns:
            for sc in abt_ln.get("schueler", []):
                if sc["name"] == name and not sc.get("ignoriert"):
                    abt_note = sc.get("note_15")
                    break
            if abt_note is not None:
                break
        # Gesamtschnitt: mean of actual HJ notes + vorherige notes for pre-aufnahme HJs
        actual_vals = []
        for hj in berechnung.HJ_ORDER:
            hd = hj_data[hj]
            if hd["is_before_aufnahme"] and hd["vorherige_note"] is not None:
                actual_vals.append(hd["vorherige_note"])
            elif not hd["is_before_aufnahme"] and hd["tatsaechlich"] is not None:
                actual_vals.append(hd["tatsaechlich"])
        gesamtschnitt = round(sum(actual_vals) / len(actual_vals), 2) if actual_vals else None
        return {
            "name": name,
            "status": s.get("status", S.SD_STATUS_AKTIV),
            "abgang_nach_hj": s.get("abgang_nach_hj"),
            "aufnahme_ab_hj": aufnahme_ab_hj,
            "hj": hj_data,
            "abt_note": abt_note,
            "gesamtschnitt": gesamtschnitt,
        }

    rows_aktiv = [_build_row(s) for s in aktiv]
    rows_ausgeschieden = [_build_row(s) for s in ausgeschieden]

    return render_template(
        "grades/kurs_gesamt_uebersicht.html",
        rows_aktiv=rows_aktiv,
        rows_ausgeschieden=rows_ausgeschieden,
        hj_order=berechnung.HJ_ORDER,
        hj_slots_map=hj_slots_map,
        valid_slots=valid_slots,
        data=data,
    )

# coding=utf-8
"""Tests for issue #14: limiting concurrent MSA iterations by number of CPUs."""

import csv
import fcntl
import importlib
import io
import os
import pickle
import sqlite3
import subprocess
import sys
import time
import types
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import MSA_QGIS_Main_msa_subprocess as msa_sub


def _record_concurrency_worker(
    iteration,
    spacing,
    scenario_dict,
    save_directory,
    dict_nest_rule,
    dict_rule_tree,
    file_name,
    windrose,
    fit_stats,
    number_of_entries,
    nested,
    n_of_sites,
    n_of_taxa,
    n_of_vegcom,
    run_type,
    random_seed,
    make_csv_maps,
):
    """Top-level picklable worker used by setupMSA concurrency tests."""
    lock_path = os.path.join(save_directory, "concurrency.lock")
    state_path = os.path.join(save_directory, "concurrency_state.txt")
    iter_log_path = os.path.join(save_directory, f"iter_{iteration}.txt")

    def _update_active(delta):
        with open(lock_path, "a+") as lock_file:
            fcntl.flock(lock_file, fcntl.LOCK_EX)
            try:
                if os.path.exists(state_path):
                    with open(state_path, "r") as sf:
                        cur, max_seen = [int(x) for x in sf.read().strip().split(",")]
                else:
                    cur, max_seen = 0, 0
                cur += delta
                if cur > max_seen:
                    max_seen = cur
                with open(state_path, "w") as sf:
                    sf.write(f"{cur},{max_seen}")
            finally:
                fcntl.flock(lock_file, fcntl.LOCK_UN)

    _update_active(1)
    try:
        time.sleep(0.15)
        with open(iter_log_path, "w") as f:
            f.write(f"{iteration},{random_seed}")
    finally:
        _update_active(-1)


def _create_minimal_msa_sqlite(db_path):
    """Create a minimal valid temp_file_sql_input.sqlite database for runMSA."""
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()
    cursor.execute(
        "CREATE TABLE basemap("
        "msa_id INT PRIMARY KEY, geom_x REAL, geom_y REAL, "
        "veg_com TEXT, chance_to_happen INT)"
    )
    points = [
        (1, 0.0, 0.0, "Empty", 0),
        (2, 100.0, 0.0, "Empty", 0),
        (3, 0.0, 100.0, "Empty", 0),
        (4, 100.0, 100.0, "Empty", 0),
    ]
    cursor.executemany("INSERT INTO basemap VALUES (?, ?, ?, ?, ?)", points)

    cursor.execute(
        "CREATE TABLE sampling_sites("
        "site_name TEXT PRIMARY KEY, sample_x REAL, sample_y REAL, "
        "sample_is_lake TEXT, snapped_x REAL, snapped_y REAL, msa_id INT)"
    )
    cursor.execute(
        'INSERT INTO sampling_sites VALUES ("site1", 0.0, 0.0, "False", 0.0, 0.0, 1)'
    )

    cursor.execute(
        "CREATE TABLE taxa("
        "taxon_code TEXT PRIMARY KEY, full_name TEXT, fall_speed REAL, RelPP REAL)"
    )
    cursor.execute('INSERT INTO taxa VALUES ("Bet", "Betula", 0.024, 1.0)')

    cursor.execute("CREATE TABLE vegcom_list(veg_com TEXT PRIMARY KEY)")
    cursor.execute('INSERT INTO vegcom_list VALUES ("Forest")')

    cursor.execute(
        "CREATE TABLE vegcom(veg_com TEXT, taxon_code TEXT, vegcom_percent REAL)"
    )
    cursor.execute('INSERT INTO vegcom VALUES ("Forest", "Bet", 100.0)')

    cursor.execute(
        "CREATE TABLE dist_dir("
        "msa_id INT, site_name TEXT, distance REAL, direction TEXT)"
    )
    for msa_id, dist in [(1, 0.0), (2, 100.0), (3, 100.0), (4, 141.42)]:
        cursor.execute(
            "INSERT INTO dist_dir VALUES (?, ?, ?, ?)",
            (msa_id, "site1", dist, "N"),
        )

    cursor.execute(
        "CREATE TABLE pseudo_points("
        "pseudo_id INT PRIMARY KEY, site_name TEXT, msa_id INT, "
        "direction TEXT, distance REAL, geom_x REAL, geom_y REAL, veg_com TEXT)"
    )
    cursor.execute(
        'INSERT INTO pseudo_points VALUES (0, "site1", 1, "NE", 35.35, 50.0, 50.0, "empty")'
    )

    cursor.execute(
        "CREATE TABLE PollenLookup(distance REAL PRIMARY KEY, Bet_DW REAL)"
    )
    for dist, dw in [(35.35, 0.5), (100.0, 0.25), (141.42, 0.1)]:
        cursor.execute("INSERT INTO PollenLookup VALUES (?, ?)", (dist, dw))

    cursor.execute(
        "CREATE TABLE maps("
        "map_id TEXT, iteration INT, likelihood_met BOOL, "
        "like_thres_sites REAL, like_thres_cumul REAL, likelihood_cumul REAL, "
        '"likelihood_site1" REAL, "percent_Forest" REAL)'
    )
    cursor.execute(
        "CREATE TABLE simulated_pollen("
        "map_id TEXT, site_name TEXT, sim_Bet_percent REAL)"
    )

    conn.commit()
    conn.close()


def _create_minimal_rule_pickles(save_dir):
    """Write minimal rule and rule-tree pickle files with one deterministic rule."""
    dict_nest_rule = {
        1: [1, "Rule 1", "Forest", "(Re)place", 100.0, 0, 0, False, True, ["Empty"], {"Empty": [None]}]
    }
    dict_rule_tree = {
        1: [[], [], None, 1, False]
    }
    with open(os.path.join(save_dir, "temp_save_rule_dict.pkl"), "wb") as f:
        pickle.dump(dict_nest_rule, f)
    with open(os.path.join(save_dir, "temp_save_ruletree_dict.pkl"), "wb") as f:
        pickle.dump(dict_rule_tree, f)
    return dict_nest_rule, dict_rule_tree


def _setup_minimal_msa_tables_for_spy(save_dir):
    """Create minimal sqlite DB and rule dicts needed by setupMSA before spawning."""
    db_path = os.path.join(save_dir, "temp_file_sql_input.sqlite")
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()
    cursor.execute("CREATE TABLE simulated_pollen(map_id TEXT, site_name TEXT)")
    cursor.execute("CREATE TABLE maps(map_id TEXT, iteration INT)")
    conn.commit()
    conn.close()
    return _create_minimal_rule_pickles(save_dir)


def _install_qgis_stubs(monkeypatch):
    """Install lightweight PyQt5-compatible stubs for QGIS custom widgets/modules."""
    from PyQt5 import QtCore, QtGui, QtWidgets

    qgis_mod = types.ModuleType("qgis")
    qgis_pyqt = types.ModuleType("qgis.PyQt")
    qgis_pyqt.uic = __import__("PyQt5.uic", fromlist=["uic"])
    qgis_pyqt.QtWidgets = QtWidgets
    qgis_pyqt.QtCore = QtCore
    qgis_pyqt.QtGui = QtGui
    qgis_core = types.ModuleType("qgis.core")
    qgis_core.QgsProject = types.SimpleNamespace(
        instance=lambda: types.SimpleNamespace(
            crs=lambda: types.SimpleNamespace(authid=lambda: "EPSG:4326"),
            mapLayers=lambda: {},
        )
    )
    qgis_core.QgsCoordinateReferenceSystem = lambda s="": types.SimpleNamespace(authid=lambda: s)
    qgis_utils = types.ModuleType("qgis.utils")
    qgis_utils.iface = types.SimpleNamespace(
        mapCanvas=lambda: types.SimpleNamespace(layerCount=lambda: 0),
        messageBar=lambda: types.SimpleNamespace(pushMessage=lambda *a, **kw: None),
    )

    class _DummyCollapsibleGroupBox(QtWidgets.QGroupBox):
        def __getattr__(self, _name):
            return lambda *a, **kw: None

    class _DummyExtentGroupBox(_DummyCollapsibleGroupBox):
        extentChanged = QtCore.pyqtSignal()

        def setMapCanvas(self, _canvas):
            pass

    class _DummyFileWidget(QtWidgets.QWidget):
        fileChanged = QtCore.pyqtSignal()
        GetDirectory = 0
        GetFile = 1

        def __init__(self, parent=None):
            super().__init__(parent)
            self._path = ""

        def setFilter(self, _flt):
            pass

        def setFilePath(self, path):
            self._path = path

        def filePath(self):
            return self._path

        def __getattr__(self, _name):
            return lambda *a, **kw: None

    for header_name in ["qgscollapsiblegroupbox", "qgsextentgroupbox", "qgsfilewidget"]:
        mod = types.ModuleType(header_name)
        mod.QgsCollapsibleGroupBox = _DummyCollapsibleGroupBox
        mod.QgsExtentGroupBox = _DummyExtentGroupBox
        mod.QgsFileWidget = _DummyFileWidget
        monkeypatch.setitem(sys.modules, header_name, mod)

    monkeypatch.setitem(sys.modules, "qgis", qgis_mod)
    monkeypatch.setitem(sys.modules, "qgis.PyQt", qgis_pyqt)
    monkeypatch.setitem(sys.modules, "qgis.core", qgis_core)
    monkeypatch.setitem(sys.modules, "qgis.utils", qgis_utils)


def test_ui_has_cpu_spinbox_default_1(monkeypatch):
    """Verify the Qt UI defines spinBox_nOfCpus with minimum 1 and default 1."""
    ui_path = REPO_ROOT / "MSA_QGIS_dialog_base.ui"
    tree = ET.parse(ui_path)
    widgets = {w.attrib["name"]: w for w in tree.findall(".//widget") if "name" in w.attrib}
    assert "spinBox_nOfCpus" in widgets
    assert "label_nOfCpus" in widgets

    props = {
        p.attrib["name"]: p.find("number").text
        for p in widgets["spinBox_nOfCpus"].findall("property")
        if p.find("number") is not None
    }
    assert props["minimum"] == "1"
    assert props["value"] == "1"
    assert int(props["maximum"]) >= 1

    _install_qgis_stubs(monkeypatch)
    from PyQt5 import QtWidgets, uic

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    assert app is not None
    form_cls, base_cls = uic.loadUiType(str(ui_path))
    dlg = base_cls()
    form = form_cls()
    form.setupUi(dlg)
    assert form.label_nOfCpus.text() == "Number of CPUs"
    assert form.spinBox_nOfCpus.minimum() == 1
    assert form.spinBox_nOfCpus.value() == 1
    assert form.spinBox_nOfCpus.maximum() >= 1


def test_check_input_parses_cpus_and_preserves_legacy_default(monkeypatch, tmp_path):
    """checkInput parses 19th line n_of_cpus, defaults to 1 on 18 lines, and rejects <1."""
    base_lines = [
        str(tmp_path),
        "0",
        "2",
        "4",
        "100",
        "False",
        "0.0",
        "0.0",
        "Square Chord Distance",
        "False",
        "False",
        "10",
        "False",
        "1",
        "1",
        "1",
        "333",
        "0",
    ]

    monkeypatch.setattr(sys, "stdin", io.StringIO("\n".join(base_lines + ["4"])))
    parsed = msa_sub.checkInput()
    assert parsed[-1] == 4
    assert parsed[-2] == "0"

    monkeypatch.setattr(sys, "stdin", io.StringIO("\n".join(base_lines)))
    parsed_legacy = msa_sub.checkInput()
    assert parsed_legacy[-1] == 1
    assert parsed_legacy[-2] == "0"

    monkeypatch.setattr(sys, "stdin", io.StringIO("\n".join(base_lines + ["0"])))
    with pytest.raises(SystemExit):
        msa_sub.checkInput()


@pytest.mark.parametrize(
    "n_iters,n_cpus,expected_min_peak,expected_max_peak",
    [
        (4, 1, 1, 1),
        (6, 2, 2, 2),
        (2, 4, 1, 2),
    ],
)
def test_setup_msa_respects_cpu_concurrency_limit(
    monkeypatch, tmp_path, n_iters, n_cpus, expected_min_peak, expected_max_peak
):
    """setupMSA never launches more than n_of_cpus worker processes simultaneously."""
    save_dir = str(tmp_path)
    dict_nest_rule, dict_rule_tree = _setup_minimal_msa_tables_for_spy(save_dir)
    monkeypatch.setattr(msa_sub, "runMSA", _record_concurrency_worker)

    msa_sub.setupMSA(
        dict_rule_tree=dict_rule_tree,
        dict_nest_rule=dict_nest_rule,
        spacing="100",
        save_directory=save_dir,
        file_name="temp_file_sql_input.sqlite",
        windrose="False",
        fit_stats=["0.0", "0.0", "Square Chord Distance", "False", "False"],
        number_of_entries=4,
        nested="False",
        n_of_sites=1,
        n_of_taxa=1,
        n_of_vegcom=1,
        run_type="2",
        random_seed=333,
        make_csv_maps="0",
        number_of_iters=n_iters,
        n_of_cpus=n_cpus,
    )

    with open(tmp_path / "concurrency_state.txt", "r") as sf:
        final_active, max_seen = [int(x) for x in sf.read().strip().split(",")]

    assert final_active == 0
    assert expected_min_peak <= max_seen <= expected_max_peak

    expected_seed = 333
    for i in range(1, n_iters + 1):
        expected_seed += i
        content = (tmp_path / f"iter_{i}.txt").read_text().strip()
        assert content == f"{i},{expected_seed}"


def test_subprocess_end_to_end_with_cpu_limit(tmp_path):
    """End-to-end execution of MSA_QGIS_Main_msa_subprocess.py with n_of_cpus=2."""
    save_dir = str(tmp_path)
    _create_minimal_msa_sqlite(os.path.join(save_dir, "temp_file_sql_input.sqlite"))
    _create_minimal_rule_pickles(save_dir)

    stdin_payload = "\n".join(
        [
            save_dir,
            "0",
            "2",
            "4",
            "100",
            "False",
            "0.0",
            "0.0",
            "Square Chord Distance",
            "False",
            "True",
            "4",
            "False",
            "1",
            "1",
            "1",
            "333",
            "0",
            "2",
        ]
    )

    result = subprocess.run(
        [sys.executable, "-u", str(REPO_ROOT / "MSA_QGIS_Main_msa_subprocess.py")],
        input=stdin_payload,
        text=True,
        capture_output=True,
        check=True,
    )
    assert "Subprocess end reached" in result.stdout

    out_conn = sqlite3.connect(os.path.join(save_dir, "MSA_output.sqlite"))
    maps_rows = out_conn.execute(
        "SELECT map_id, iteration, percent_Forest FROM maps ORDER BY iteration"
    ).fetchall()
    pollen_rows = out_conn.execute(
        "SELECT map_id, site_name, sim_Bet_percent FROM simulated_pollen ORDER BY map_id"
    ).fetchall()
    out_conn.close()

    assert [row[1] for row in maps_rows] == [1, 2, 3, 4]
    assert all(row[2] == pytest.approx(100.0) for row in maps_rows)
    assert len(pollen_rows) == 4
    assert all(row[2] == pytest.approx(100.0) for row in pollen_rows)

    with open(os.path.join(save_dir, "simulated_pollen_output.csv"), newline="") as f:
        csv_pollen = list(csv.reader(f))
    assert len(csv_pollen) == 5

    with open(
        os.path.join(save_dir, "simulated_likelihood_and_landscape.csv"), newline=""
    ) as f:
        csv_maps = list(csv.reader(f))
    assert len(csv_maps) == 5


def test_dialog_save_and_load_preserves_n_of_cpus(monkeypatch, tmp_path):
    """MsaQgisDialog.saveInput and loadInput round-trip spinBox_nOfCpus."""
    _install_qgis_stubs(monkeypatch)
    from PyQt5 import QtWidgets

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    assert app is not None

    # Register repo root as a lightweight package so relative imports in MSA_QGIS_dialog resolve
    pkg_name = "msa_q_pkg"
    pkg = types.ModuleType(pkg_name)
    pkg.__path__ = [str(REPO_ROOT)]
    monkeypatch.setitem(sys.modules, pkg_name, pkg)
    dialog_mod = importlib.import_module(f"{pkg_name}.MSA_QGIS_dialog")

    dlg = dialog_mod.MsaQgisDialog(None)
    assert dlg.spinBox_nOfCpus.value() == 1

    dlg.spinBox_iter.setValue(10)
    dlg.spinBox_nOfCpus.setValue(4)
    csv_path = tmp_path / "inputstate.csv"
    dlg.saveInput(str(csv_path), str(tmp_path))

    dlg.spinBox_iter.setValue(0)
    dlg.spinBox_nOfCpus.setValue(1)
    dlg.loadInput(str(csv_path))

    assert dlg.spinBox_iter.value() == 10
    assert dlg.spinBox_nOfCpus.value() == 4

    # Legacy inputstate.csv without 'n of cpus' preserves default 1
    legacy_csv = tmp_path / "legacy_inputstate.csv"
    with open(legacy_csv, "w", newline="") as f:
        csv.writer(f).writerow(["n of iterations", 7])
    dlg.spinBox_nOfCpus.setValue(1)
    dlg.loadInput(str(legacy_csv))
    assert dlg.spinBox_iter.value() == 7
    assert dlg.spinBox_nOfCpus.value() == 1

    # Verify MSA_QGIS.py passes spinBox_nOfCpus.value() on stdin after make_csv_maps
    plugin_src = (REPO_ROOT / "MSA_QGIS.py").read_text()
    assert "{make_csv_maps}\\n{self.dlg.spinBox_nOfCpus.value()}" in plugin_src

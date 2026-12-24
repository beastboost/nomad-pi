from app.routers import dashboard


def _device(tmp_path, name, load=None):
    folder = tmp_path / name
    folder.mkdir()
    if load is not None:
        (folder / "load").write_text(load)


def test_gpu_load_from_devfreq(tmp_path):
    _device(tmp_path, "dmc", "12@1560000000Hz")
    _device(tmp_path, "fb000000.gpu", "37@700000000Hz\n")
    assert dashboard.get_gpu_percent(str(tmp_path)) == 37.0


def test_no_gpu_load_is_unknown_and_not_zero(tmp_path):
    assert dashboard.get_gpu_percent(str(tmp_path / "missing")) is None
    _device(tmp_path, "dmc", "12@1560000000Hz")
    assert dashboard.get_gpu_percent(str(tmp_path)) is None
    _device(tmp_path, "1800000.gpu")
    assert dashboard.get_gpu_percent(str(tmp_path)) is None


def test_odd_gpu_load(tmp_path):
    _device(tmp_path, "mali0", "busy")
    assert dashboard.get_gpu_percent(str(tmp_path)) is None


def test_stats_have_the_field():
    assert "gpu_percent" in dashboard.get_system_stats()

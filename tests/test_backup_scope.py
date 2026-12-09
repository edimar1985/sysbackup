from app.services.backup import normalize_backup_scope


def test_physical_mode_normalizes_to_cluster_scope():
    assert normalize_backup_scope('physical', 'projeto') == ('physical', 'ALL')


def test_logical_mode_preserves_selected_database():
    assert normalize_backup_scope('logical', 'projeto') == ('logical', 'projeto')

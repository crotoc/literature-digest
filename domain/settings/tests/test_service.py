from domain.settings.service import (
    delete_account_setting,
    get_account_setting,
    get_site_setting,
    list_account_settings,
    resolve_setting,
    set_account_setting,
    set_site_setting,
)

ACCOUNT = 1
OTHER_ACCOUNT = 2


# ── resolve_setting 三级回退 ───────────────────────────────────────────────


def test_resolve_setting_falls_back_to_default_when_nothing_set(db):
    resolution = resolve_setting(db, module="exporting", key="default_csl_style", default="apa")
    assert resolution.value == "apa"
    assert resolution.source == "default"


def test_resolve_setting_account_overrides_site(db):
    set_site_setting(db, module="exporting", key="default_csl_style", value="chicago")
    set_account_setting(db, account_id=ACCOUNT, module="exporting", key="default_csl_style", value="mla")

    resolution = resolve_setting(
        db, module="exporting", key="default_csl_style", account_id=ACCOUNT, default="apa"
    )
    assert resolution.value == "mla"
    assert resolution.source == "account"


def test_resolve_setting_account_override_is_scoped_per_account(db):
    set_account_setting(db, account_id=ACCOUNT, module="exporting", key="default_csl_style", value="mla")

    resolution = resolve_setting(
        db, module="exporting", key="default_csl_style", account_id=OTHER_ACCOUNT, default="apa"
    )
    assert resolution.value == "apa"
    assert resolution.source == "default"


# ── 站点级 CRUD ────────────────────────────────────────────────────────────


def test_set_site_setting_is_upsert(db):
    set_site_setting(db, module="exporting", key="default_csl_style", value="chicago")
    updated = set_site_setting(db, module="exporting", key="default_csl_style", value="mla")
    assert updated.value == "mla"
    assert get_site_setting(db, module="exporting", key="default_csl_style") == "mla"


# ── 账号级 CRUD ────────────────────────────────────────────────────────────


def test_delete_account_setting_removes_it(db):
    set_account_setting(db, account_id=ACCOUNT, module="exporting", key="default_csl_style", value="mla")
    delete_account_setting(db, account_id=ACCOUNT, module="exporting", key="default_csl_style")
    assert get_account_setting(db, account_id=ACCOUNT, module="exporting", key="default_csl_style") is None


def test_list_account_settings_scoped_per_account(db):
    set_account_setting(db, account_id=ACCOUNT, module="exporting", key="default_csl_style", value="mla")
    set_account_setting(
        db, account_id=OTHER_ACCOUNT, module="exporting", key="default_csl_style", value="apa"
    )

    assert len(list_account_settings(db, account_id=ACCOUNT)) == 1

"""
Test Plaid configuration and connectivity for cash management.

Validates that:
1. config/plaid-config.json has valid structure and real credentials
2. Access tokens exist for all Plaid-enabled banks (bank_2, bank_3)
3. config/entities.json has correct bank_id → LLC mappings
4. Plaid API can be reached with each access token
5. Account matching works (last-4 digits from entities.json found in Plaid)

Usage:
    python -m pytest tests/test_plaid_config.py -v
    python -m pytest tests/test_plaid_config.py -v --live   # includes API calls
"""

import json
import pytest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = ROOT / "config"

# Local-first, matching core.config_loader: real credentials live in
# config/local/ (gitignored); the tracked copies are CHANGE_ME templates.
from core.config_loader import config_path as _config_path  # noqa: E402

# NOT opt-in. The live checks below are READ-ONLY (balances / account
# listings — no money moves), so they run whenever real Plaid credentials are
# configured and skip naming what is missing otherwise. `--live` remains
# accepted as a CLI flag for compatibility but no longer decides anything.
from tests.capabilities import plaid_reason               # noqa: E402

_PLAID_SKIP = plaid_reason()

PLAID_CONFIG  = _config_path("plaid-config.json")
ENTITIES_FILE = _config_path("entities.json")
BANKS_FILE    = _config_path("banks.json")


# ── Config file structure tests (offline, no API calls) ──────────

class TestPlaidConfigStructure:
    """Validate config/plaid-config.json exists and has correct structure."""

    def test_plaid_config_exists(self):
        assert PLAID_CONFIG.exists(), f"{PLAID_CONFIG} not found"

    def test_plaid_config_valid_json(self):
        with open(PLAID_CONFIG, encoding="utf-8") as f:
            cfg = json.load(f)
        assert isinstance(cfg, dict)

    def test_plaid_config_has_required_fields(self):
        with open(PLAID_CONFIG, encoding="utf-8") as f:
            cfg = json.load(f)
        assert "client_id" in cfg, "Missing client_id"
        assert "secret" in cfg, "Missing secret"
        assert "environment" in cfg, "Missing environment"
        assert "access_tokens" in cfg, "Missing access_tokens"

    def test_plaid_credentials_not_placeholders(self):
        with open(PLAID_CONFIG, encoding="utf-8") as f:
            cfg = json.load(f)
        cid = cfg["client_id"]
        sec = cfg["secret"]
        assert cid and not cid.startswith("FILL_IN") and not cid.startswith("YOUR_"), \
            f"client_id is still a placeholder: {cid}"
        assert sec and not sec.startswith("FILL_IN") and not sec.startswith("YOUR_"), \
            "secret is still a placeholder"

    def test_environment_is_valid(self):
        with open(PLAID_CONFIG, encoding="utf-8") as f:
            cfg = json.load(f)
        assert cfg["environment"] in ("production", "sandbox"), \
            f"Invalid environment: {cfg['environment']}"


class TestAccessTokens:
    """Validate access tokens exist for Plaid-enabled banks."""

    def _load_plaid_config(self):
        with open(PLAID_CONFIG, encoding="utf-8") as f:
            return json.load(f)

    def _load_entities(self):
        with open(ENTITIES_FILE, encoding="utf-8") as f:
            return json.load(f)

    def _plaid_bank_keys(self):
        """Get bank keys that have entities needing Plaid (bank_2, bank_3)."""
        entities_cfg = self._load_entities()
        bank_keys = set()
        for entity in entities_cfg["entities"]:
            bk = entity.get("bank_id", "")
            if bk in ("bank_2", "bank_3"):
                bank_keys.add(bk)
        return bank_keys

    def test_access_tokens_dict_exists(self):
        cfg = self._load_plaid_config()
        assert isinstance(cfg["access_tokens"], dict)

    def test_bank_2_has_token(self):
        cfg = self._load_plaid_config()
        token = cfg["access_tokens"].get("bank_2", "")
        assert token, "bank_2 (F&M Bank) access token is empty"
        assert len(token) > 10, f"bank_2 token looks too short: {token[:8]}..."

    def test_bank_3_has_token(self):
        cfg = self._load_plaid_config()
        token = cfg["access_tokens"].get("bank_3", "")
        assert token, "bank_3 (Bluevine) access token is empty"
        assert len(token) > 10, f"bank_3 token looks too short: {token[:8]}..."

    def test_all_plaid_banks_have_tokens(self):
        """Every entity on bank_2 or bank_3 needs an access token."""
        cfg = self._load_plaid_config()
        plaid_banks = self._plaid_bank_keys()
        tokens = cfg.get("access_tokens", {})
        missing = [bk for bk in plaid_banks if not tokens.get(bk)]
        assert not missing, f"Missing access tokens for: {', '.join(missing)}"

    def test_no_empty_token_strings(self):
        cfg = self._load_plaid_config()
        for bank_key, token in cfg["access_tokens"].items():
            if token:  # skip intentionally empty
                assert token.strip() == token, f"{bank_key} token has whitespace"
                assert len(token) >= 10, f"{bank_key} token suspiciously short"


class TestEntityBankMappings:
    """Validate entities.json has correct bank_id references."""

    def _load_entities(self):
        with open(ENTITIES_FILE, encoding="utf-8") as f:
            return json.load(f)

    def test_entities_file_exists(self):
        assert ENTITIES_FILE.exists(), f"{ENTITIES_FILE} not found"

    @staticmethod
    def _banked_entities(entities_cfg):
        """Entities that are expected to hold a bank account.

        Offset entities (owned outright, no PPA and no invoicing) have no bank
        account by design, so they carry no bank_id.
        """
        return [e for e in entities_cfg["entities"]
                if (e.get("revenue_model") or "ppa") != "offset"]

    def test_all_banked_entities_have_bank_id(self):
        entities_cfg = self._load_entities()
        banked = self._banked_entities(entities_cfg)
        assert banked, "no banked entities configured"
        for entity in banked:
            assert "bank_id" in entity, f"{entity['legal_name']} missing bank_id"

    def test_offset_entities_have_no_bank(self):
        """An offset entity must not be wired to a bank — it has no cash flows."""
        entities_cfg = self._load_entities()
        offset = [e for e in entities_cfg["entities"]
                  if e.get("revenue_model") == "offset"]
        if not offset:
            pytest.skip("no offset entities configured")
        for entity in offset:
            assert not entity.get("bank_id"), \
                f"offset entity {entity['legal_name']} unexpectedly has bank_id"

    def test_entities_on_plaid_banks_have_account_numbers(self):
        """Entities on Plaid-linked banks should have operating account numbers."""
        entities_cfg = self._load_entities()
        with open(PLAID_CONFIG, encoding="utf-8") as f:
            plaid_banks = set(json.load(f).get("access_tokens", {}))
        if not plaid_banks:
            pytest.skip("no Plaid-linked banks configured")
        checked = 0
        for entity in self._banked_entities(entities_cfg):
            if entity.get("bank_id") in plaid_banks:
                oper = entity.get("operating_account_number", "")
                assert oper and oper != "xxx", \
                    f"{entity['legal_name']} on {entity['bank_id']} has no operating_account_number"
                checked += 1
        if not checked:
            pytest.skip("no entities mapped to Plaid-linked banks")

    def test_every_entity_bank_id_is_defined(self):
        """Each entity's bank_id must exist in banks.json — no dangling refs."""
        entities_cfg = self._load_entities()
        with open(BANKS_FILE, encoding="utf-8") as f:
            banks = json.load(f)
        known = {b.get("id") for b in banks.get("banks", [])} or set(banks.keys())
        for entity in self._banked_entities(entities_cfg):
            bk = entity.get("bank_id")
            assert bk in known, f"{entity['legal_name']} references unknown bank {bk!r}"


# ── Live API tests (only with --live flag) ───────────────────────

@pytest.fixture(scope="session")
def plaid_client():
    """Create a Plaid API client from config."""
    try:
        import plaid  # noqa: F401 — availability probe
        from plaid import ApiClient, Configuration, Environment
        from plaid.api import plaid_api
    except ImportError:
        pytest.skip("plaid-python not installed")

    with open(PLAID_CONFIG, encoding="utf-8") as f:
        cfg = json.load(f)

    env_map = {
        "sandbox":    Environment.Sandbox,
        "production": Environment.Production,
    }
    env = env_map.get(cfg["environment"], Environment.Production)

    configuration = Configuration(
        host=env,
        api_key={
            "clientId": cfg["client_id"],
            "secret":   cfg["secret"],
        }
    )
    return plaid_api.PlaidApi(ApiClient(configuration))


class TestLivePlaidAPI:
    """Live Plaid API tests — only run with --live flag."""

    @pytest.mark.skipif(bool(_PLAID_SKIP), reason=_PLAID_SKIP)
    def test_bank_2_token_works(self, plaid_client, live):
        from plaid.model.accounts_get_request import AccountsGetRequest
        with open(PLAID_CONFIG, encoding="utf-8") as f:
            cfg = json.load(f)
        token = cfg["access_tokens"]["bank_2"]
        resp = plaid_client.accounts_get(AccountsGetRequest(access_token=token))
        accounts = resp["accounts"]
        assert len(accounts) > 0, "bank_2 returned 0 accounts"
        print(f"\n  bank_2 (F&M Bank): {len(accounts)} accounts found")
        for a in accounts:
            bal = a["balances"]["current"]
            print(f"    • {a['name']} (•••{a['mask']}) = ${bal:,.2f}" if bal else f"    • {a['name']} (•••{a['mask']})")

    @pytest.mark.skipif(bool(_PLAID_SKIP), reason=_PLAID_SKIP)
    def test_bank_3_token_works(self, plaid_client, live):
        from plaid.model.accounts_get_request import AccountsGetRequest
        with open(PLAID_CONFIG, encoding="utf-8") as f:
            cfg = json.load(f)
        token = cfg["access_tokens"]["bank_3"]
        resp = plaid_client.accounts_get(AccountsGetRequest(access_token=token))
        accounts = resp["accounts"]
        assert len(accounts) > 0, "bank_3 returned 0 accounts"
        print(f"\n  bank_3 (Bluevine): {len(accounts)} accounts found")
        for a in accounts:
            bal = a["balances"]["current"]
            print(f"    • {a['name']} (•••{a['mask']}) = ${bal:,.2f}" if bal else f"    • {a['name']} (•••{a['mask']})")

    @pytest.mark.skipif(bool(_PLAID_SKIP), reason=_PLAID_SKIP)
    def test_entity_account_numbers_match_plaid(self, plaid_client, live):
        """Verify that operating account last-4 digits from entities.json exist in Plaid."""
        from plaid.model.accounts_get_request import AccountsGetRequest
        with open(PLAID_CONFIG, encoding="utf-8") as f:
            cfg = json.load(f)
        with open(ENTITIES_FILE, encoding="utf-8") as f:
            entities_cfg = json.load(f)

        plaid_banks = {"bank_2", "bank_3"}
        for entity in entities_cfg["entities"]:
            # Entities without a bank_id (e.g. a cash-purchase residential
            # portfolio) have no Plaid connection to verify.
            if entity.get("bank_id") not in plaid_banks:
                continue
            token = cfg["access_tokens"][entity["bank_id"]]
            resp = plaid_client.accounts_get(AccountsGetRequest(access_token=token))
            masks = {a["mask"] for a in resp["accounts"] if a.get("mask")}

            oper_num = entity["operating_account_number"].lstrip("x")
            if oper_num and oper_num != "xx":
                assert oper_num in masks, \
                    f"{entity['legal_name']}: operating account •••{oper_num} not found in Plaid. Available: {masks}"
                print(f"  ✓ {entity['short_name']}: operating •••{oper_num} matched")
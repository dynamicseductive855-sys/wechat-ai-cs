# E2E Test Suite Ready

## Test Runner
- Command: `.\.venv\Scripts\python.exe -m pytest tests/e2e -v` (or `.\.venv\Scripts\python.exe -m tests.e2e.run_e2e --tier all`)
- Expected: all 117 tests pass with exit code 0 (note: 12 tests marked `@pytest.mark.browser` use Playwright with Microsoft Edge `channel="msedge"` / `C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe` and skip cleanly unless `playwright` is installed in `.venv` or `--require-browser` is passed; run `.\.venv\Scripts\python.exe -m pytest tests/e2e -m "not browser" -v` for the 105 HTTP/packaging/static-UI tests if `playwright` is absent).

## Coverage Summary
| Tier | Count | Description |
|------|------:|-------------|
| 1. Feature Coverage | 49 | 7 isolated happy-path tests per feature area (`E2E-1`..`E2E-7`) |
| 2. Boundary & Corner | 49 | 7 boundary, negative & error-handling tests per feature area (`E2E-1`..`E2E-7`) |
| 3. Cross-Feature | 12 | Pairwise combinations across Import, KB/FTS5, Mock Chat, P2 Judge, Guardrails, Multi-Account, Webhook & UI |
| 4. Real-World Application | 7 | Full E-commerce DM, Noisy Friend Group P2+Anti-Troll, Lead Capture, Multi-Channel Webhook+Mock, Compliance+Multi-Account Audit, 5-Module Edge UI/Visual, Packaging/`start.bat`/Cleanliness |
| **Total** | **117** | Strictly opaque-box (`0` `app.*` imports), `py_compile` & `pytest --collect-only` verified |

## Feature Checklist
| Feature | Tier 1 | Tier 2 | Tier 3 | Tier 4 |
|---------|:------:|:------:|:------:|:------:|
| E2E-1: Startup, Packaging & Auth Gate | 7 | 7 | ✓ | ✓ |
| E2E-2: Knowledge Presets, CRUD & Chinese FTS5 Search | 7 | 7 | ✓ | ✓ |
| E2E-3: Contacts, Pause/Lists & Chat History Import | 7 | 7 | ✓ | ✓ |
| E2E-4: Mock WeChat DM (Debounce, Context, Non-Text, Feedback) | 7 | 7 | ✓ | ✓ |
| E2E-5: Mock Group (`@`, P2 Unmentioned Judge, Cooldown & Candidates) | 7 | 7 | ✓ | ✓ |
| E2E-6: Persona, LLM Config, Guardrails, Webhook & Stats | 7 | 7 | ✓ | ✓ |
| E2E-7: Web Console UI, Gradients, Animations & Zero Runtime Errors | 7 | 7 | ✓ | ✓ |

## Suite Artifacts (`d:\Agent协助区\wechat-ai-cs\tests\e2e\`)
- `tests/e2e/__init__.py` — Opaque-box boundary marker
- `tests/e2e/helpers.py` — `E2EClient` (`trust_env=False`), `run_live_server` (ephemeral port + temp `DB_PATH`/`WECHAT_AI_*` + proxy stripping), `WebhookCallbackReceiver`, `send_rapid_messages_concurrently`, `inspect_start_bat`, `check_workspace_cleanliness`, Playwright Edge helpers
- `tests/e2e/conftest.py` — Pytest markers (`tier1`–`tier4`, `browser`) and collision-free `e2e_*`/`edge_*` fixtures
- `tests/e2e/run_e2e.py` — Tier-aware CLI runner (`--tier 1|2|3|4|all`, `--require-browser`) with `py -3` -> `.venv` auto-delegation
- `tests/e2e/test_tier1_features.py` — 49 Tier 1 tests
- `tests/e2e/test_tier2_boundaries.py` — 49 Tier 2 tests
- `tests/e2e/test_tier3_combinations.py` — 12 Tier 3 tests
- `tests/e2e/test_tier4_scenarios.py` — 7 Tier 4 scenarios

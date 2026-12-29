Copied from notebook-saas-be `src/test/resources/contract/` at commit 7d68f166 (2026-12-30): the answers the
backend's own contract tests pin, for the routes this SDK calls (exec, ensure-running, project, SQL, data
connections, project not found). `tests/test_contract.py` replays them. When the backend changes one of these
answers, copy the new file here; a new exec answer fails `test_every_exec_answer_the_backend_pins_is_covered`
until it has a row.

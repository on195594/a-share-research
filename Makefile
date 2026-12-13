# Local checks only. See AGENTS.md for case-specific acceptance and release gates.
.ONESHELL:
.SHELLFLAGS := -ec
.NOTPARALLEL:
.PHONY: check lint audit test research policy release-check
run = nice -n 15 uv run --offline --no-sync
pytest = $(run) pytest -x -q
ruff = nice -n 15 uvx ruff@0.11.0 check

check: lint
	nice -n 15 uvx ty@1.4.0 check --python .venv \
	    $(addprefix a_share_research/,contract.py gate.py report.py tools/control.py db.py deploy.py backup.py evidence.py model_profile.py) \
	    a_share_research/core/stock_codes.py a_share_research/core/json_schema.py \
	    $(addprefix a_share_research/core/providers/,http_common.py tushare_common.py tushare_financials.py cninfo_disclosures.py)
	nice -n 15 uvx --from import-linter==2.17 lint-imports --no-cache --no-logo
	$(MAKE) test TESTS=tests/test_layering.py

lint:
	$(ruff) --extend-select B,C4,RET,UP --extend-ignore B007,B023,B905,C408,RET503,RET504,UP035,UP038 a_share_research

audit:
	$(ruff) --select BLE,B,SIM,C4,RET,UP --statistics --exit-zero a_share_research

TESTS ?= tests/
research: override TESTS = tests/test_research_mcp.py tests/test_research_tools.py tests/test_judgment_contract.py tests/test_review_evidence.py
policy: override TESTS = tests/policy/ tests/test_overview.py $(filter-out tests/test_policy_samples.py,$(wildcard tests/test_policy_*.py))
test research policy:
	work=$$(mktemp -d)
	trap 'rm -rf -- "$$work"' EXIT
	unset TUSHARE_TOKEN REPORT_RC_DAILY_BUDGET
	export DATA_DIR="$$work/data" EVAL_REPORT_DIR="$$work/eval"
	if [ "$@" = policy ]; then $(pytest) -rs tests/test_policy_samples.py; fi
	$(pytest) $(TESTS)
	if [ "$@" = research ]; then nice -n 15 node --test 'agent-runner/tests/*.test.ts'; fi

release-check:
	git status --short -uall
	test -z "$$(git status --porcelain)"
	git merge-base --is-ancestor "$${BASE:?set BASE to live GIT_COMMIT}" HEAD
	git diff --check "$$BASE" HEAD
	git log --oneline --name-status "$$BASE..HEAD"
	$(run) python -c 'import os; from a_share_research.deploy import entry_code_changed; print("ENTRY_PATHS changed:", entry_code_changed(os.environ["BASE"], "HEAD"))'

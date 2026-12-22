# Local checks only. See AGENTS.md for case-specific acceptance and release gates.
.ONESHELL:
.SHELLFLAGS := -ec
.NOTPARALLEL:
.PHONY: check static lint audit test research policy release-check
run = nice -n 15 uv run --offline --no-sync
pytest = $(run) pytest -x -q -rs
ruff = nice -n 15 uvx ruff@0.11.0 check

check: static test
research policy: test

static: lint
	nice -n 15 uvx ty@1.4.0 check --python .venv a_share_research

lint:
	$(ruff) --extend-select B,C4,RET,UP --extend-ignore B007,B023,B905,C408,RET503,RET504,UP035,UP038 a_share_research

audit:
	$(ruff) --select BLE,B,SIM,C4,RET,UP --statistics --exit-zero a_share_research

TESTS ?= tests/
goals := $(or $(MAKECMDGOALS),check)
suite.check := tests/test_layering.py
suite.research := tests/test_research_mcp.py tests/test_research_tools.py tests/test_review_evidence.py tests/test_research_memo.py tests/test_memo_scoring.py
suite.policy := tests/policy/ tests/test_overview.py $(wildcard tests/test_policy_*.py)
# A filtered TESTS run must not narrow the requested gates.
ifneq ($(filter test,$(goals)) $(TESTS),test tests/)
focused := $(strip $(foreach goal,$(goals),$(suite.$(goal))))
endif

test:
	work=$$(mktemp -d)
	trap 'rm -rf -- "$$work"' EXIT
	unset TUSHARE_TOKEN REPORT_RC_DAILY_BUDGET
	export DATA_DIR="$$work/data" EVAL_REPORT_DIR="$$work/eval"
	export REQUIRE_POLICY_SAMPLES="$(filter policy,$(goals))"
	$(if $(filter test,$(goals)),$(pytest) $(TESTS))
	$(if $(focused),$(pytest) $(focused))
	$(if $(filter research,$(goals)),nice -n 15 agent-runner/node_modules/.bin/tsc -p agent-runner)
	$(if $(filter research,$(goals)),nice -n 15 node --test 'agent-runner/tests/*.test.ts')

release-check:
	git status --short -uall
	test -z "$$(git status --porcelain)"
	git merge-base --is-ancestor "$${BASE:?set BASE to live GIT_COMMIT}" HEAD
	git diff --check "$$BASE" HEAD
	git log --oneline --name-status "$$BASE..HEAD"
	$(run) python -c 'import os; from a_share_research.deploy import entry_code_changed; print("ENTRY_PATHS changed:", entry_code_changed(os.environ["BASE"], "HEAD"))'

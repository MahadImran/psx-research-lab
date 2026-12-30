.PHONY: doctor install build test test-collector test-all lint typecheck probe clean help

help:
	@echo "PSX Research Lab Commands:"
	@echo "  make doctor         Run environment, toolchain, and cost-guard checks"
	@echo "  make install        Install frozen Node/pnpm workspace dependencies"
	@echo "  make build          Build workspace apps and packages"
	@echo "  make test           Run all tests (TypeScript + Python)"
	@echo "  make test-collector Run Python collector tests (pytest)"
	@echo "  make lint           Run linters across codebase"
	@echo "  make typecheck      Run TypeScript typechecker"
	@echo "  make probe          Run bounded PSX read-only probe offline"
	@echo "  make clean          Clean temporary artifacts"

doctor:
	@bash scripts/doctor.sh

install:
	@pnpm install --frozen-lockfile

build:
	@pnpm build

test:
	@pnpm test
	@$(MAKE) test-collector

test-collector:
	@cd services/collector && python3 -m pytest -v

test-all: test

lint:
	@pnpm lint

typecheck:
	@pnpm typecheck

probe:
	@mkdir -p $${TMPDIR:-/tmp}/psx-probe-output
	@python3 services/collector/src/collector/probe.py --mode offline --output-dir $${TMPDIR:-/tmp}/psx-probe-output

clean:
	@rm -rf node_modules apps/*/node_modules packages/*/node_modules
	@rm -rf apps/web/dist apps/web/src/App.js apps/web/src/main.js apps/web/src/__tests__/web.test.js
	@rm -rf services/collector/.pytest_cache services/collector/__pycache__ services/collector/build services/collector/src/*.egg-info

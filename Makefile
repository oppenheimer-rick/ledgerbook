PYTHON ?= python3

.PHONY: test demo hosted
test:
	$(PYTHON) -m unittest tests.test_business_ledger -q

demo:
	$(PYTHON) -m business demo

hosted:
	$(PYTHON) -m business.hosted

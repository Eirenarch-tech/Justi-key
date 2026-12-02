# Convenience targets. Everything here is plain `python3`; no build step.
PYTHON ?= python3

.PHONY: demo demo-check test install

install:        ## install the single dependency
	$(PYTHON) -m pip install -r requirements.txt

demo:           ## guided story + the web UI left running on http://127.0.0.1:8080
	$(PYTHON) scripts/demo.py

demo-check:     ## run the story and exit (what CI runs)
	$(PYTHON) scripts/demo.py --no-serve

test:           ## unit tests (about a minute)
	$(PYTHON) -m unittest discover -s tests -v

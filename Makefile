.PHONY: demo test web worker studio doctor
RUN = uv run --env-file .env

demo:            ## The whole system on your machine, no keys needed: http://localhost:8000
	@sh scripts/dev-db.sh
	DEMO=1 DATABASE_URL=postgresql://postgres@localhost:54329/studio_growth_demo uv run uvicorn app.web:app --port 8000

test:
	@sh scripts/dev-db.sh
	uv run pytest -q

web:             ## Needs .env
	$(RUN) python -m app.db
	$(RUN) uvicorn app.web:app --port 8000

worker:          ## Needs .env, in a second terminal
	$(RUN) python -m app.jobs

studio:          ## make studio slug=your-studio
	$(RUN) python -m app.studio apply studios/$(slug).yaml

doctor:          ## make doctor slug=your-studio
	$(RUN) python -m app.studio doctor $(slug)

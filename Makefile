# Genio OS — commandes uniques (المرحلة 7)
# كل الأمر خطوة وحدة، وبلا سحر: شوف الـ target قبل ما تشغّل.

PY ?= python3
# المسار يختار وحدو: داخل الريبو، ولا برّا الريبو إذا هو على noexec (sshfs)
# — التفاصيل في scripts/venv_path.sh. GENIO_VENV=/path يفرض مسار.
VENV ?= $(shell sh scripts/venv_path.sh)
# أسماء خاصة بجنبو باش ما تتضاربش مع متغيرات البيئة (PORT موجودة برشة)
GIO_HOST ?= 127.0.0.1
GIO_PORT ?= 8099

.PHONY: help venv install lock hooks run test test-mutations verify-prod compile backup backups clean

help:
	@echo "make venv      — مسار الـ venv المستعمل ($(VENV))"
	@echo "make install   — إنشاء venv + تثبيت المتطلّبات المثبّتة (requirements.lock)"
	@echo "make lock      — تجديد requirements.lock و requirements-dev.lock (pip-compile + hashes)"
	@echo "make hooks     — تفعيل .githooks/commit-msg (حماية هوية الكوميتات)"
	@echo "make run       — تشغيل المنصّة محليًا على $(GIO_HOST):$(GIO_PORT)"
	@echo "make test      — pytest (المجموعة كاملة)"
	@echo "make test-mutations — كل عطب معروف لازم يطيّح تستاتو (هارنس #7)"
	@echo "make verify-prod — فحص الإنتاج على TN (كود + API + SSE + IP)"
	@echo "make compile   — فحص syntax لكل الـ Python"
	@echo "make backup    — نسخة احتياطية (DB + workspace + memory + rag_docs)"
	@echo "make backups   — لائحة النسخ المتوفّرة للاسترجاع"
	@echo "make clean     — حذف __pycache__ و .pytest_cache"

venv:
	@echo "$(VENV)"

install:
	@PYTHON="$(PY)" sh scripts/make_venv.sh "$(VENV)"

# بعد أي تعديل على requirements*.txt: نفس الأوامر، و نفس النسخ في CI و TN
lock:
	$(VENV)/bin/pip install --quiet "pip-tools>=7.4"
	$(VENV)/bin/pip-compile --generate-hashes --no-strip-extras --output-file=requirements.lock requirements.txt
	$(VENV)/bin/pip-compile --generate-hashes --no-strip-extras --output-file=requirements-dev.lock requirements-dev.txt

hooks:
	sh scripts/setup_githooks.sh

run:
	$(VENV)/bin/$(PY) -m uvicorn web.server:app --host $(GIO_HOST) --port $(GIO_PORT)

test:
	$(VENV)/bin/$(PY) -m pytest -q

# هارنس الميوتيشن: يبدّل الكود، يتأكّد اللي التستات تطيح، و يرجّع الملفات
# (بلا اعتماد على git: يرجّع البايتات اللي قراها و يتأكّد بالsha256)
test-mutations:
	$(VENV)/bin/$(PY) scripts/mutation_check.py

verify-prod:
	sh scripts/verify_production.sh

compile:
	$(VENV)/bin/$(PY) -m compileall -q core web tests

backup:
	bash scripts/backup.sh

backups:
	bash scripts/restore.sh --list

clean:
	find . -name __pycache__ -type d -prune -exec rm -rf {} +
	rm -rf .pytest_cache

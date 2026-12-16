FROM python:3.9

WORKDIR /app/
COPY requirements.txt /app/
RUN pip3 install --no-cache-dir -r /app/requirements.txt

COPY . /app/
# Native library of the Intrepid model checker: libs/linux/_api.so (intrepyd
# 0.11.0, BSD 3-Clause, CPython 3.9, Linux x86-64). If it is missing from the
# build context, the same build is fetched from PyPI (checksums verified).
# The hand-written Intrepid model (legitimate/, malicious/) imports it from the
# intrepyd package folder.
RUN if [ ! -f libs/linux/_api.so ]; then python3 scripts/fetch_intrepid.py libs/linux/_api.so; fi \
    && ln -sf ../libs/linux/_api.so intrepyd/_api.so

ENV PYTHONPATH="/app"
# PLC-Defuser command line (python3 -m plc_defuser --help). The hand-written
# Intrepid model of the SWaT requirements runs with
#   docker run --rm --entrypoint python3 plc-defuser malicious/check_requirements.py
ENTRYPOINT ["python3", "-m", "plc_defuser"]
CMD ["--help"]

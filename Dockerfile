FROM python:3.15-slim@sha256:0f67aa500f18586fe4e9bb124c4431661e28e5254fddab76027fc8b8fc751b8a

WORKDIR /srv
COPY requirements.txt .
# requirements.txt is hash-locked (compiled from requirements.in): pip refuses
# any distribution whose sha256 is not listed there.
RUN pip install --no-cache-dir --require-hashes -r requirements.txt
COPY app ./app
COPY site ./site

EXPOSE 7860
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "7860"]

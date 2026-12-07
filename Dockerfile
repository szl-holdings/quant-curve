FROM python:3.15-slim@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e

WORKDIR /srv
COPY requirements.txt .
# requirements.txt is hash-locked (compiled from requirements.in): pip refuses
# any distribution whose sha256 is not listed there.
RUN pip install --no-cache-dir --require-hashes -r requirements.txt
COPY app ./app
COPY site ./site

EXPOSE 7860
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "7860"]

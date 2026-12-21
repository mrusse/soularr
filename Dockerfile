FROM python:3.11-alpine

WORKDIR /app

COPY requirements.txt soularr.py run.sh .
COPY webui/ webui/
COPY resources/ resources/

RUN apk add --no-cache bash tini procps \
    && pip install --no-cache-dir -r requirements.txt \
    && sed -i 's/\r$//' run.sh \
    && chmod +x run.sh

ENV PYTHONUNBUFFERED=1
ENV IN_DOCKER=Yes

EXPOSE 8265

ENTRYPOINT ["tini", "-g", "--"]
CMD ["/app/run.sh"]

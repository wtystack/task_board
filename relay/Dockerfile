FROM python:3.12-slim
WORKDIR /app
COPY relay.py .
ENV PYTHONUNBUFFERED=1
USER nobody
CMD ["python", "relay.py"]

FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY tracemind ./tracemind
COPY docs ./docs
RUN useradd -r -u 10001 tracemind && mkdir -p /data && chown tracemind /data
USER tracemind
EXPOSE 8000
CMD ["python", "-m", "tracemind.app"]

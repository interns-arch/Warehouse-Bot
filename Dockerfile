FROM python:3.12-slim
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
COPY scripts ./scripts
ENV DATA_DIR=/srv/data
VOLUME /srv/data
EXPOSE 3011
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "3011"]

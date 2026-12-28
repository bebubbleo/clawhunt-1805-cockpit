FROM python:3.12-slim
WORKDIR /app
COPY app.py generate_data.py validate_sql.py openapi.json ./
ENV HOST=0.0.0.0 PORT=8000 DB_PATH=/data/app.db
RUN mkdir -p /data
VOLUME ["/data"]
EXPOSE 8000
CMD ["python3", "app.py"]

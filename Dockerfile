FROM python:3.11-alpine
WORKDIR /app
COPY app.py .
COPY static/ static/
CMD ["python3", "-u", "app.py"]

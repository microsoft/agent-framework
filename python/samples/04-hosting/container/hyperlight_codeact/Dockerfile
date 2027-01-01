FROM python:3.12-slim

ENV PYTHONNOUSERSITE=1

WORKDIR /app/user_agent

COPY requirements.txt .
RUN pip install --no-cache-dir --pre -r requirements.txt
COPY main.py .

EXPOSE 8088

CMD ["python", "main.py"]

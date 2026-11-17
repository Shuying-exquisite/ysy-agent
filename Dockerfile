FROM python:3.11-slim

WORKDIR /app
COPY agent.py /app/agent.py

ENV AGENT_PORT=9100
EXPOSE 9100

CMD ["python3", "-u", "/app/agent.py"]

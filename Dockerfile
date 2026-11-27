FROM python:3.13-slim
WORKDIR /app
RUN pip install --no-cache-dir aiohttp==3.14.5
COPY proxy.py .
ENV PYTHONDONTWRITEBYTECODE=1
USER 10001:10001
CMD ["python", "proxy.py"]

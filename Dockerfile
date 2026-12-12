FROM python:3.12-slim

# Set working directory & timezone (IST for NSE/MCX market hours)
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV TZ=Asia/Kolkata
ENV PORT=8080

# Install system dependencies + tzdata
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    tzdata \
    && ln -snf /usr/share/zoneinfo/$TZ /etc/localtime && echo $TZ > /etc/timezone \
    && rm -rf /var/lib/apt/lists/*

# Copy requirements and install
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy project files (.env excluded via .dockerignore)
COPY . .

# Expose HTTP healthcheck port for blitz.cloud / cloud PaaS
EXPOSE 8080

# Run the trading engine
CMD ["python", "main.py", "--broker", "angel"]

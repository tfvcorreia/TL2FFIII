FROM python:3.11-slim

WORKDIR /code

# Copy and install dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy application
COPY app /code/app

# The app runs as this user, not root. 568 is the ID TrueNAS uses for apps
RUN groupadd --gid 568 app && useradd --uid 568 --gid app --no-create-home app && mkdir -p /app/data
COPY docker-entrypoint.sh /usr/local/bin/
ENTRYPOINT ["docker-entrypoint.sh"]

# Expose port
EXPOSE 8000

# Run application
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]

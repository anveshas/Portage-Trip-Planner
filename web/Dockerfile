FROM python:3.12-slim
WORKDIR /app
COPY web/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt
COPY web /app
# Admin CSS/JS for WhiteNoise (DJANGO_DEBUG=1 only for this build step).
RUN DJANGO_DEBUG=1 python manage.py collectstatic --noinput
ENV PYTHONDONTWRITEBYTECODE=1
EXPOSE 8000
CMD ["gunicorn", "config.wsgi:application", "--bind", "0.0.0.0:8000"]

# Эхо по кругу в своём образе: та же служба, что в engines/ring, поверх
# python:3.12-slim. База названа отпечатком: образ собирается одинаково и
# через месяц, а ревью видит, на чём он стоит.
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
WORKDIR /app
COPY ring_engine ./ring_engine
ENV PYTHONUNBUFFERED=1
CMD ["python", "-m", "ring_engine.server"]

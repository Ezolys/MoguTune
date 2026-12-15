FROM python:3.13-slim-bookworm

WORKDIR /code

# glib の断片化・arena 膨張を抑える (メモリ消費削減)
RUN apt-get update \
	&& apt-get install -y --no-install-recommends libjemalloc2 \
	&& rm -rf /var/lib/apt/lists/*
ENV LD_PRELOAD=libjemalloc.so.2
# pymalloc を無効化し Python オブジェクトの確保も jemalloc に通す
ENV PYTHONMALLOC=malloc

COPY ./requirements.txt /code/requirements.txt
COPY core/ /code/core/

RUN pip install --no-cache-dir --upgrade -r /code/requirements.txt

COPY main.py /code/main.py
COPY mogutune/*.py /code/mogutune/
COPY mogutune/storage/*.py /code/mogutune/storage/
COPY mogutune/cogs/commands/*.py /code/mogutune/cogs/commands/
COPY mogutune/quiz/*.py /code/mogutune/quiz/
COPY pyproject.toml /code/

CMD ["python", "/code/main.py"]

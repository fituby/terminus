# syntax=docker/dockerfile:1
ARG UBUNTU_VERSION=26.04

FROM docker.io/library/ubuntu:${UBUNTU_VERSION} AS llama-build

ARG LLAMA_CPP_TAG=b12849
ARG LLAMA_CPP_SHA256=22ea3aba6fcb40e13fc6ea9473b7ad865ea35112366b91d43962aa4c75691851

RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential cmake ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /src
RUN curl -fsSL -o llama.tar.gz "https://github.com/ggml-org/llama.cpp/archive/refs/tags/${LLAMA_CPP_TAG}.tar.gz" \
    && echo "${LLAMA_CPP_SHA256}  llama.tar.gz" | sha256sum -c - \
    && tar -xzf llama.tar.gz --strip-components=1 \
    && rm llama.tar.gz

RUN cmake -S . -B build -DCMAKE_BUILD_TYPE=Release \
        -DGGML_NATIVE=OFF -DGGML_BACKEND_DL=ON -DGGML_CPU_ALL_VARIANTS=ON \
        -DLLAMA_BUILD_TESTS=OFF -DLLAMA_BUILD_EXAMPLES=OFF -DLLAMA_BUILD_APP=OFF \
        -DLLAMA_BUILD_UI=OFF -DLLAMA_USE_PREBUILT_UI=OFF -DLLAMA_OPENSSL=OFF \
        -DLLAMA_BUILD_NUMBER="${LLAMA_CPP_TAG#b}" -DLLAMA_BUILD_COMMIT="${LLAMA_CPP_TAG}" \
    && cmake --build build --target llama-server -j "$(nproc)" \
    && mkdir -p /opt/llama \
    && cp build/bin/llama-server LICENSE /opt/llama/ \
    && find build -name '*.so*' -exec cp -P {} /opt/llama/ \;


FROM docker.io/library/ubuntu:${UBUNTU_VERSION} AS runtime

RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 libgomp1 ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 10001 --user-group --no-create-home --home-dir /nonexistent terminus \
    && mkdir -p /data \
    && chown terminus:terminus /data

COPY --from=llama-build /opt/llama/ /opt/llama/
COPY LICENSE /app/
COPY terminus/ /app/terminus/

ENV PATH=/opt/llama:${PATH} \
    LD_LIBRARY_PATH=/opt/llama \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DATA_DIR=/data

ARG TERMINUS_VERSION=dev
ENV TERMINUS_VERSION=${TERMINUS_VERSION}

WORKDIR /app
USER 10001:10001
VOLUME ["/data"]
ENTRYPOINT ["python3", "-m", "terminus"]


FROM runtime AS test
COPY tests/ /app/tests/
RUN python3 -m unittest discover -s tests -t .


FROM runtime

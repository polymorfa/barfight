# The JavaScript clients as executables of `bun compile`: with the JavaScript inside (--no-aot) and compiled to machine code (experimental).
# Built on top of the image of the message results, which stays as it is.
ARG BASE
FROM ${BASE} AS compile
USER 0
WORKDIR /aot
COPY sets/bun-aot/build.sh ./
RUN sh build.sh

FROM ${BASE}
USER 0
COPY --from=compile /out/ /app/bin/
COPY sets/run.py /app/sets/
RUN mkdir -p /work/store && chown -R 1000:1000 /work && chmod -R a+rX /app
USER 1000:1000
ENTRYPOINT ["python3", "-B", "/app/sets/run.py"]

# Builds Baileys from one commit of its public repository, with the steps of clients/node/from-source.sh. The output is only the finished package.
ARG NODE_IMAGE
ARG RUST_IMAGE
FROM ${NODE_IMAGE} AS node
FROM ${RUST_IMAGE} AS source
COPY --from=node /usr/local/ /usr/node/
COPY sets/candidate/tools.sh /
RUN PATH="/usr/node/bin:$PATH" sh /tools.sh
ARG COMMIT
COPY sets/candidate/source.sh /
RUN PATH="/usr/node/bin:$PATH" sh /source.sh "$COMMIT" /out/baileys-7.4.0-candidate
FROM scratch
COPY --from=source /out/ /

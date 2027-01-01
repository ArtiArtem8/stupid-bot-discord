FROM eclipse-temurin:21-jre-jammy

WORKDIR /opt/Lavalink
RUN useradd --system --uid 322 --user-group \
    --home-dir /opt/Lavalink --no-create-home \
    --shell /usr/sbin/nologin lavalink \
    && install -d -o 322 -g 322 /opt/Lavalink/plugins

COPY --chown=322:322 Lavalink.jar /opt/Lavalink/Lavalink.jar
COPY --chown=322:322 plugins/ /opt/Lavalink/plugins/

COPY SHA256SUMS ./
RUN sha256sum Lavalink.jar plugins/*.jar | diff -u SHA256SUMS -

COPY --chown=322:322 application.yml /opt/Lavalink/application.yml

EXPOSE 2333
USER 322:322
ENTRYPOINT ["java", "-jar", "/opt/Lavalink/Lavalink.jar"]

FROM mcr.microsoft.com/dotnet/sdk:10.0@sha256:20ea3ff66cb468380b277c332b64cf816a385e44179a11f43fbd9385de4b0f60 AS build
WORKDIR /src
COPY . .
RUN dotnet restore \
    && dotnet publish -c Release --no-restore -o /publish \
    && cp -R "$(dotnet msbuild -nologo -getProperty:PkgMicrosoft_Agents_AI_Monty)" /monty-package

# Use the installer and locked bridge from the exact package the application restored.
FROM docker.io/library/rust:1.99-bookworm@sha256:e6f2cff35d0f309acf8433b4f05878ed77092602c5065cc81801177da0bb3a9c AS native
COPY --from=build /monty-package /monty-package
ARG MONTY_RUNTIME_WHEEL
RUN bash /monty-package/native/install.sh /native

FROM mcr.microsoft.com/dotnet/aspnet:10.0@sha256:482bca7e7729e4a3231f67968b91a9ae167943e8d9f1c9b3e8f4ec0216c3afeb
WORKDIR /app
COPY --from=build /publish .
COPY --from=native /native ./native
COPY session-entrypoint.sh /usr/local/bin/session-entrypoint.sh
ENV HOME=/home/session ASPNETCORE_URLS=http://+:8088 DOTNET_EnableDiagnostics=0
RUN mkdir -p /home/session
EXPOSE 8088

# Foundry mounts the session home after image creation. Only the entrypoint needs root.
USER root
ENTRYPOINT ["/bin/sh", "/usr/local/bin/session-entrypoint.sh"]

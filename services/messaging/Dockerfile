# The messaging service's image: the framework's base image, which already holds every 3tears package and what each
# needs, with the command that serves. Nothing is copied in, so this directory holds no code.
#
# Built by `docker buildx bake threetears-messaging` from the 3tears root (docker-bake.hcl), which passes the base image
# built with it. deployment.yaml beside this file shows how to run it.
ARG THREETEARS_BASE=threetears-base:latest
FROM ${THREETEARS_BASE}

# a base image without a package the service loads fails here, and not when the first pod starts
RUN ["python", "-c", "import threetears.messaging.service.cli"]

# THREETEARS_MESSAGING_PORT's own default: the API, /healthz/live and /healthz/ready
EXPOSE 8080

# the base image's tini stays PID 1 and passes SIGTERM on, which closes every stream before the process ends. Other
# commands: `python -m threetears.messaging migrate` and `... add-customer`
CMD ["python", "-m", "threetears.messaging"]

FROM ubuntu:24.04
ENV DEBIAN_FRONTEND=noninteractive PYTHONUNBUFFERED=1
RUN apt-get update && apt-get install -y --no-install-recommends \
    qemu-system-x86 qemu-utils curl ca-certificates genisoimage python3 python3-yaml \
    util-linux socat && rm -rf /var/lib/apt/lists/* && \
    useradd --system --uid 10002 --no-create-home --shell /usr/sbin/nologin sandbox-vm
WORKDIR /opt/kvm
COPY kvm/ /opt/kvm/
COPY runner/app.py runner/core.py /opt/kvm/guest/
EXPOSE 8001
CMD ["python3", "/opt/kvm/launch.py"]

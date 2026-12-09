# Reuses the FlareSolverr image (Chromium + Xvfb + Python already there) so the extra layer is tiny.
FROM ghcr.io/flaresolverr/flaresolverr:latest
USER root
RUN pip install --no-cache-dir patchright==1.64.4 ddddocr==1.6.1 \
 && install -d -o flaresolverr -g flaresolverr /samples
COPY solver.py /solver/solver.py
USER flaresolverr
WORKDIR /solver
ENV PYTHONUNBUFFERED=1
ENTRYPOINT ["xvfb-run", "-a", "-s", "-screen 0 1280x800x24", "python3", "/solver/solver.py"]

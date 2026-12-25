# Source this first. SCRATCH is a directory outside the repository for caches and binaries.
: "${SCRATCH:?set SCRATCH to a temporary directory}"
export GOTOOLCHAIN=local GOFLAGS=-mod=mod GOPROXY=off CGO_ENABLED=0
export GOCACHE="$SCRATCH/gocache-worker" GOPATH="$SCRATCH/gopath-worker"

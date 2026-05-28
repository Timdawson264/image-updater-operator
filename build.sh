#!/bin/bash

IMAGE=quay.io/tidawson/image-updater:latest
podman build -t $IMAGE .
podman push $IMAGE

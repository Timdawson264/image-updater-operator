FROM alpine

RUN apk add --no-cache python3 py3-kubernetes tini skopeo 

ADD main.py /

ENTRYPOINT ["/sbin/tini", "-g", "--"]
CMD python3 /main.py

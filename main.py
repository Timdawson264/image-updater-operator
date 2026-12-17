#!/usr/bin/python3

from kubernetes import client, config, watch
from kubernetes.leaderelection import leaderelection
from kubernetes.leaderelection.leaderelectionrecord import LeaderElectionRecord
from kubernetes.leaderelection import electionconfig

from pprint import pprint
from urllib.parse import urlparse
from datetime import datetime, timezone
import sys
import subprocess
import json
import uuid
import sched
import time
import threading
import logging
import signal
import socket
import argparse
import os

OP_NAME = "image-updater-operator"
DEFAULT_PERIOD = int( 3600 )
DEFAULT_LOCK_NAMESPACE = "image-updater-operator"
DEFAULT_LOCK_NAME = "image-updater-operator-leader"
SA_NAMESPACE_FILE = "/var/run/secrets/kubernetes.io/serviceaccount/namespace"
LOCK_REQUEST_TIMEOUT = 10 #seconds, so a hung API call cannot stall election or shutdown
SKOPEO_TIMEOUT = 60 #seconds per registry lookup
annotation_enable = 'image-updater.k8s.tdawson.co.nz/enable'
annotations_wref = 'image-updater.k8s.tdawson.co.nz/watch-ref'
annotations_status = 'image-updater.k8s.tdawson.co.nz/status'
annotations_period = 'image-updater.k8s.tdawson.co.nz/period'

scheduler = sched.scheduler(time.time, time.sleep)
image_map = dict() #map of gen_key -> desired latest image version 

#key is gen_key output - used to find entry in schedular
#watched_resources = dict()

#Leader-election lock on a coordination.k8s.io/v1 Lease.
#Same get/create/update contract as the library's ConfigMapLock (the py3-kubernetes package in
#the image may predate the library's own LeaseLock), plus release() so a standby can take over
#on its next retry instead of waiting out the lease when we exit.
class LeaseLock:
    def __init__( self, name, namespace, identity ):
        self.api = client.CoordinationV1Api()
        self.name = name
        self.namespace = namespace
        self.identity = str( identity )
        self.lease = None
        #Set by release(): no further create/update, so a renew cannot re-take the lease.
        self.releasing = threading.Event()

    #Returns (True, record) when the lease exists, otherwise (False, ApiException).
    def get( self, name, namespace ):
        try:
            self.lease = self.api.read_namespaced_lease( name, namespace, _request_timeout=LOCK_REQUEST_TIMEOUT )
        except client.exceptions.ApiException as e:
            return False, e

        record = LeaderElectionRecord( None, None, None, None )
        spec = self.lease.spec
        if spec:
            record.holder_identity = spec.holder_identity or None
            if spec.lease_duration_seconds:
                record.lease_duration = str( spec.lease_duration_seconds )
            if spec.acquire_time:
                record.acquire_time = record_time( spec.acquire_time )
            if spec.renew_time:
                record.renew_time = record_time( spec.renew_time )
        return True, record

    def create( self, name, namespace, election_record ):
        if self.releasing.is_set():
            return False
        body = client.V1Lease(
            metadata=client.V1ObjectMeta( name=name ),
            spec=self.fill_spec( client.V1LeaseSpec(), election_record )
        )
        try:
            self.lease = self.api.create_namespaced_lease( namespace, body, _request_timeout=LOCK_REQUEST_TIMEOUT )
            return True
        except client.exceptions.ApiException as e:
            logging.info( f"Failed to create leader lease: {e.status} {e.reason}" )
            return False

    #Replaces the lease read by the last get(); its resourceVersion makes this fail on a concurrent change.
    def update( self, name, namespace, updated_record ):
        if self.releasing.is_set() or self.lease is None:
            return False
        self.lease.spec = self.fill_spec( self.lease.spec or client.V1LeaseSpec(), updated_record )
        try:
            self.lease = self.api.replace_namespaced_lease( name, namespace, self.lease, _request_timeout=LOCK_REQUEST_TIMEOUT )
            return True
        except client.exceptions.ApiException as e:
            logging.info( f"Failed to update leader lease: {e.status} {e.reason}" )
            return False

    #The library's LeaderElectionRecord has no leader_transitions, so count them here like the Go client does:
    #+1 when an existing Lease (renew_time set) changes holder, including a takeover after release().
    def fill_spec( self, spec, record ):
        if spec.renew_time is not None and spec.holder_identity != record.holder_identity:
            spec.lease_transitions = ( spec.lease_transitions or 0 ) + 1
        elif spec.lease_transitions is None:
            spec.lease_transitions = 0
        spec.holder_identity = record.holder_identity
        spec.lease_duration_seconds = int( record.lease_duration )
        spec.acquire_time = lease_time( record.acquire_time )
        spec.renew_time = lease_time( record.renew_time )
        return spec

    #Clear the holder if it is still us. Safe to call from any thread, more than once, or as a follower.
    def release( self ):
        self.releasing.set()
        for _ in range( 3 ):
            try:
                lease = self.api.read_namespaced_lease( self.name, self.namespace, _request_timeout=LOCK_REQUEST_TIMEOUT )
                if lease.spec is None or lease.spec.holder_identity != self.identity:
                    logging.info( "Not holding the leader lease, nothing to release" )
                    return
                lease.spec.holder_identity = None
                lease.spec.lease_duration_seconds = 1
                self.api.replace_namespaced_lease( self.name, self.namespace, lease, _request_timeout=LOCK_REQUEST_TIMEOUT )
                logging.info( "Released leader lease" )
                return
            except client.exceptions.ApiException as e:
                if e.status == 409: #lease changed under us (an in-flight renew), re-read and retry
                    continue
                logging.exception( "Failed to release leader lease" )
                return
            except Exception:
                logging.exception( "Failed to release leader lease" )
                return
        logging.error( "Gave up releasing leader lease after repeated conflicts" )

#Election records hold str(naive local datetime) (see leaderelection.py); a Lease holds UTC MicroTime.
def lease_time( record_str ):
    t = datetime.fromisoformat( record_str )
    if t.tzinfo is None:
        t = t.astimezone()
    t = t.astimezone( timezone.utc )
    #isoformat() drops the fraction when it is 0, which the API server's MicroTime parser rejects.
    if t.microsecond == 0:
        t = t.replace( microsecond=1 )
    return t

def record_time( lease_dt ):
    return str( lease_dt.astimezone().replace( tzinfo=None ) )

leader_lock = None

#Exit the process, handing the leader lease back first.
#os._exit, not sys.exit: this is called from threads, where sys.exit only ends the thread.
def release_and_exit( code ):
    if leader_lock is not None:
        leader_lock.release()
    logging.shutdown()
    os._exit( code )

def die():
    logging.error( "DIE()" )
    release_and_exit( 1 )

def gen_key( input ):
        return  "key_" + input.kind + "_"+ input.metadata.namespace + "_" + input.metadata.name

#Terrible O(N) lookup.
def find_in_sched( obj ):
    key = gen_key( obj )
    evt = list( filter(lambda d: "key" in d.kwargs and d.kwargs["key"] == key, scheduler.queue) )
    if len( evt ) > 0:
        return evt[0]
    else:
        return None

#Another Terrible O(N) remove func
def remove_from_sched( obj ):
    evt = find_in_sched( obj )
    if evt:
        logging.debug( f"REMOVED Schedualed evt {evt.kwargs}" )
        scheduler.cancel(evt)

#A watch ref that cannot be resolved (skopeo failed, timed out or gave no digest).
class DigestError( Exception ):
    pass

#TODO: replace this with a request to the api
#Times out so a hung registry cannot block the single scheduler thread, and turns skopeo's
#failures into one DigestError carrying skopeo's own message.
def get_ref_digest( image_str ):
    try:
        proc = subprocess.run(
              ( "/usr/bin/skopeo", "--override-os", "linux", "inspect", "--no-tags", "--no-creds", "docker://"+image_str ),
              capture_output=True, text=True, timeout=SKOPEO_TIMEOUT
            )
    except subprocess.TimeoutExpired:
        raise DigestError( f"{image_str}: skopeo timed out after {SKOPEO_TIMEOUT}s" )

    if proc.returncode != 0:
        lines = ( proc.stderr or "" ).strip().splitlines()
        raise DigestError( f"{image_str}: skopeo exited {proc.returncode}: {lines[-1] if lines else 'no output'}" )

    try:
        digest = json.loads( proc.stdout )["Digest"]
    except ( ValueError, KeyError, TypeError ):
        raise DigestError( f"{image_str}: skopeo output has no Digest" )
    if not isinstance( digest, str ) or not digest.startswith( "sha256:" ):
        raise DigestError( f"{image_str}: unexpected digest {digest!r}" )
    return digest



#Parses the watch-ref annotation. Missing, empty, invalid or non-object -> {}.
def parse_watch_ref_annotation( input ):
    a_images = (input.metadata.annotations or {}).get( annotations_wref )
    if not a_images:
        return {}
    try:
        j = json.loads( a_images )
        if isinstance( j, dict ):
            return j
        logging.error( f"{gen_key( input )}: watch-ref annotation is not a JSON object, ignoring it" )
    except Exception:
        logging.exception( f"{gen_key( input )}: failed to parse watch-ref annotation, ignoring it" )
    return {}

#Returns a dict of all containers: images from the supplied deplyment/daemonset.
#image returned is the desired ref to watch - aka the original refs.
#The annotation wins for the containers it names; any container it does not name
#(e.g. watch-ref: "{}", or a sidecar added later) is filled in from the container spec.
def get_container_watch_refs( input ):
    key = gen_key( input )
    containers = input.spec.template.spec.containers
    cont_names = { cont.name for cont in containers }

    images = dict()
    for name, ref in parse_watch_ref_annotation( input ).items():
        if name not in cont_names:
            logging.warning( f"{key}: watch-ref names container {name} which does not exist, skipping" )
            continue
        if not isinstance( ref, str ) or not ref:
            logging.warning( f"{key}: watch-ref for container {name} is not a non-empty string ({ref!r}), using the container spec" )
            continue
        images[name] = ref

    #Fill in anything the annotation did not cover from the container spec.
    for cont in containers:
        if cont.name in images:
            continue
        if "sha256" in cont.image:
            logging.warning(f"Container {cont.name} in deployment {input.metadata.name} already using sha256 image-ref, You may need to manually set the watch-ref annotation")
            continue
        logging.info( f"{key}: no watch-ref for container {cont.name}, using {cont.image} from the container spec" )
        images[cont.name] = cont.image
    return images

def get_container_images( deploy ):
    containers = deploy.spec.template.spec.containers
    images = dict()
    for cont in containers:
            images[cont.name] = cont.image
    return images

#checks if any images can be updated in a deployment
def check_image_update( client, deploy ):
    deploy_name = deploy.metadata.name
    deploy_ns = deploy.metadata.namespace
    logging.debug(  f"Checking {deploy_ns}/{deploy_name} for image updates"  ) 

    watch_images = get_container_watch_refs(deploy)
    current_images = get_container_images( deploy )
    new_images = dict()

    for cont,watch_img in watch_images.items():
        if cont not in current_images:
            logging.warning( f"{deploy_ns}/{deploy_name}: watch-ref names container {cont} which does not exist, skipping" )
            continue
        #check the current digest for the watch ref; one unresolvable ref must not hold back the other containers
        try:
            digest = get_ref_digest( watch_img )
        except DigestError as e:
            logging.error( f"{deploy_ns}/{deploy_name}: container {cont}: cannot resolve watch ref: {e}" )
            continue
        cur_img = current_images[cont]
        new_img = watch_img.split(":")[0] + "@" + digest
        if new_img != cur_img:
            new_images[ cont ] = new_img
            logging.info( f"Container: {cont} Current Img:{cur_img} Updating to {new_img}" )
    
    if len( new_images ) > 0 :
        cont_imgs = [ { "name": k, "image": v } for (k,v) in new_images.items() ]
        patch = { "spec": { "template" : { "spec": { "containers": cont_imgs }}}}

        #TODO: wrap in try execpt
        resp = client.AppsV1Api().patch_namespaced_deployment( 
                deploy_name, 
                deploy_ns, 
                patch,
                pretty=True, 
                field_manager=OP_NAME, 
                field_validation="Strict"
            )


def set_watch_ref_annotation( client, deploy ):

    cont_images = json.dumps(  get_container_watch_refs( deploy ) )
    deploy_name = deploy.metadata.name
    deploy_ns = deploy.metadata.namespace

    patch = {"metadata":{"annotations":{ annotations_wref : cont_images }}}

    #TODO: wrap in try execpt
    resp = client.AppsV1Api().patch_namespaced_deployment( 
            deploy_name, 
            deploy_ns, 
            patch,
            pretty=True, 
            field_manager=OP_NAME, 
            field_validation="Strict"
        )

def set_update_status_annotation( client, deploy ):
    deploy_name = deploy.metadata.name
    deploy_ns = deploy.metadata.namespace

    status = { 
        "last-checked": int(time.time()) 
    }
    status_json = json.dumps(status)

    patch = {
        "metadata": { 
            "annotations": { 
                    annotations_status: status_json 
                } 
            }
        }
        
    #TODO: wrap in try execpt
    logging.info( "Updating Last-Checked" )
    resp = client.AppsV1Api().patch_namespaced_deployment( 
            deploy_name, 
            deploy_ns, 
            patch,
            pretty=True, 
            field_manager=OP_NAME, 
            field_validation="Strict"
        )


def get_annotations( deploy ):
    return deploy.metadata.annotations or {}

def get_check_period( deploy ):
    raw = get_annotations( deploy ).get( annotations_period )
    if raw:
        try:
            return int( raw )
        except Exception:
            logging.exception( f"{gen_key( deploy )}: failed to parse period annotation {raw!r}, using default" )

    return DEFAULT_PERIOD

def get_last_check( deploy ):
    #A missing, empty or partial status annotation just means "never checked".
    raw_annotation = get_annotations( deploy ).get( annotations_status )
    if raw_annotation:
        try:
            j = json.loads( raw_annotation )
            if isinstance( j, dict ) and "last-checked" in j:
                return int( j[ "last-checked" ] )
        except Exception:
            logging.exception( f"{gen_key( deploy )}: failed to parse status annotation {raw_annotation!r}" )

    return 0

def sched_args( obj ):
    return {
        "kind": obj.kind,
        "namespace": obj.metadata.namespace,
        "name": obj.metadata.name,
        "key": gen_key( obj )
    }

def update_and_check( obj ):
    #update status, aka last check time first, this means that any following update events contain the new time.
    #A failure here (registry down, bad ref, API error) must not stop the object being rescheduled.
    try:
        set_update_status_annotation( client, obj )
        check_image_update( client, obj )
    except Exception:
        logging.exception( f"{gen_key( obj )}: image update check failed" )

def get_and_reconsile( **args ):
    assert( "name" in args )
    assert( "namespace" in args )
    assert( "kind" in args )

    logging.info( f"Scheduled update ts: {time.time()} {args}")

    if args["kind"] == "Deployment":
        try:
            obj = client.AppsV1Api().read_namespaced_deployment( args["name"], args["namespace"] )
        except client.exceptions.ApiException as e:
            if e.status == 404:
                logging.info( f"{args['key']}: deployment gone, no longer watching" )
                return
            logging.exception( f"{args['key']}: failed to read deployment, retrying later" )
            scheduler.enter( DEFAULT_PERIOD, 5, get_and_reconsile, (), kwargs=args )
            return

        if annotation_enable_chk(obj):
            update_and_check( obj )
            #Recursive addition to schedular loop.
            scheduler.enter( get_check_period( obj ), 5, get_and_reconsile, (), kwargs=sched_args( obj ) )

    
def reconsile_add(obj):
    #Drop any existing entry so a re-list after a watch restart does not double-schedule.
    remove_from_sched( obj )

    #this has no side effects
    set_watch_ref_annotation( client, obj )

    last = get_last_check( obj )
    now = int(time.time())
    period = get_check_period( obj )
    logging.info( f"{gen_key( obj )}: time until update: { period - (now-last) }" ) 

    if (now - last) >  period:
        update_and_check( obj )
    else:
        period = period - (now-last)

    scheduler.enter( period , 5, get_and_reconsile, (), kwargs=sched_args( obj ) )

def annotation_enable_chk(d):
    return get_annotations( d ).get( annotation_enable, "" ).lower() == "true"

def dump_monitored_obj():
    objs = list( filter(lambda d: "key" in d.kwargs, scheduler.queue) ) 
    for o in objs:
        info = o.kwargs
        logging.info( f'Watching kind {info["kind"]} in namespace {info["namespace"]} {info["name"]}' )


#when we add more watches https://engineering.bitnami.com/articles/kubernetes-async-watches.html
def start_controller():
    logging.info("Contoller started")

    #Lambda to run in another thread.
    #scheduler.run() returns as soon as the queue is empty (it is empty at start-up, before the
    #watch has added anything), so keep re-running it. A failing job is logged, not fatal.
    def sched_runner():
        while True:
            try:
                scheduler.run(blocking=True)
            except Exception:
                logging.exception( "scheduled job failed" )
            time.sleep(1)

    try:
        #Start schedualr thread.
        sched_thread = threading.Thread(target=sched_runner, daemon=True)
        sched_thread.start()


        api_client = client.AppsV1Api()
        w = watch.Watch()
        for event in w.stream(api_client.list_deployment_for_all_namespaces):
            logging.info("Event: %s %s %s" % (event['type'], event['object'].kind, event['object'].metadata.name))
            d = event['object']
            key = gen_key( event['object'] )


            if annotation_enable_chk(d) and event['type'] == "ADDED":
                #One bad deployment must not take the whole operator down.
                try:
                    reconsile_add( d )
                except Exception:
                    logging.exception( f"{key}: reconcile failed" )

            #Check if the Annotation was removed, attempt to remove from sched if not enabled.
            if not annotation_enable_chk(d) and event['type'] == "MODIFIED":
                remove_from_sched( d )

            if event['type'] == "DELETED":
                remove_from_sched( d )

        logging.info("Watch ended")
    except Exception:
        logging.exception( "Uncaught Exception" )
    finally:
        die()

def stop_controller():
    logging.warning("No longer the leader")
    #Usually the lease is already lost and this is a no-op, but leading also stops when
    #start_controller raises, and then we still hold it.
    release_and_exit(1)

def on_signal( signum, frame ):
    logging.warning( f"Received {signal.Signals( signum ).name}, shutting down" )
    release_and_exit(0)

#Namespace the pod runs in, from its service account token mount; None outside a cluster.
def own_namespace():
    try:
        with open( SA_NAMESPACE_FILE ) as f:
            return f.read().strip() or None
    except OSError:
        return None

#CLI args win over env vars, which win over the defaults.
def parse_args( argv=None ):
    parser = argparse.ArgumentParser( prog=OP_NAME )
    parser.add_argument( "--lease-namespace",
        default=os.environ.get( "LEASE_NAMESPACE" ) or own_namespace() or DEFAULT_LOCK_NAMESPACE,
        help="namespace of the leader-election Lease (env LEASE_NAMESPACE; default: the pod's own "
             f"namespace, or {DEFAULT_LOCK_NAMESPACE} outside a cluster)" )
    parser.add_argument( "--lease-name",
        default=os.environ.get( "LEASE_NAME" ) or DEFAULT_LOCK_NAME,
        help=f"name of the leader-election Lease (env LEASE_NAME; default {DEFAULT_LOCK_NAME})" )
    return parser.parse_args( argv )

def main():
    #TODO: more args
    # --global = check all namespace
    # --namespace = check only this namespace (deployments to watch)
    # --in-cluster = use svc account and in cluster env config.
    args = parse_args()

    global leader_lock

    config.load_config()

    # Leader election on a coordination.k8s.io Lease. The hostname (pod name) makes the holder readable
    # in `kubectl get lease`; the uuid keeps it unique across restarts of the same pod.
    candidate_id = f"{socket.gethostname()}_{uuid.uuid4()}"
    leader_lock = LeaseLock(args.lease_name, args.lease_namespace, candidate_id)
    logging.warning( f"Leader election on Lease {args.lease_namespace}/{args.lease_name} as {candidate_id}" )

    # Pod deletion sends SIGTERM (tini forwards it); hand the lease back instead of dying with it.
    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    leader = electionconfig.Config(leader_lock, lease_duration=60,
                               renew_deadline=45, retry_period=30, onstarted_leading=start_controller,
                               onstopped_leading=stop_controller)

    leaderelection.LeaderElection(leader).run()


if __name__ == '__main__':
    main()
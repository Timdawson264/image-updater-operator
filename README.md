# Why
This operator is a super simple way to automatically keep deployments up to date with software releases. this is intended to be a watchtower replacement for kubernetes.

The goal is to eventually have an annotation to link a deployment to a `Imagebuilder` CRD (from the simple-image-builder operator)  to allow new builds to trigger image updates. This will efectivly allow for a primative replacement of `imagestreams` without the massive ammount of integration normally required.

## Annotations
An example to check regsitery every two hours, for new image version

```
image-updater.k8s.tdawson.co.nz/enable: "true"
image-updater.k8s.tdawson.co.nz/period: "3600"
```


This annotations is set by operator when first run  red_name is from the image propertie of each container this must not be a short name!
This can also be set by the user to hardcode which image version is used to keep update to date.

```
image-updater.k8s.tdawson.co.nz/watch-ref: {
     "Container-Name": "ref_name", 
     "Container2-name": "ref_name" 
    }
```

The map does not have to name every container. Any container it leaves out (including `watch-ref: "{}"`)
is watched using the image from its container spec, and names that match no container are ignored with a warning.
A container whose spec image is already pinned to an `@sha256:` digest cannot be filled in this way: give it an
explicit entry in the map, or it is skipped.

## Leader election
Replicas elect a leader through a `coordination.k8s.io` Lease, which the leader hands back on shutdown.

| CLI arg | env | default |
|---|---|---|
| `--lease-namespace` | `LEASE_NAMESPACE` | the pod's own namespace, or `image-updater-operator` outside a cluster |
| `--lease-name` | `LEASE_NAME` | `image-updater-operator-leader` |

CLI args win over env vars. The helm chart sets both env vars from `leaderElection.namespace` (empty = release
namespace) and `leaderElection.leaseName`, and creates the lease Role/RoleBinding in that namespace.

### TODO:

- Add helm chart to deploy, with service account + role bindings
- replace `sched.scheduler` with a custom implimentation that allows easier removal by key, and also adding a new earlier class while waiting for next.
- implement removing class from scheduler on delete/removal or disalbe of annotation.
- add support for daemonset
- rewrite the maze..... of functions
- add support from namespacing this controller to manage a single namespace.
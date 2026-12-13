# ImagePullBackOff and ErrImagePull

Kubernetes cannot download the container image.

## Diagnose

Read the Events block of kubectl describe pod. 'manifest unknown' means the tag does not exist. 'unauthorized' or 'denied' means bad registry credentials. 'toomanyrequests' means a registry rate limit.

## Fix

Fix the tag, or recreate the imagePullSecret and attach it to the service account. On ECR check the node role has AmazonEC2ContainerRegistryReadOnly; tokens expire after 12 hours. For rate limits use a pull-through cache.

## Escalate

Escalate to the platform team when several namespaces fail to pull at once.

---
schema: 1
type: feature
scope: presigned-uploads
date: 2026-12-16
title: A tool can hand a client a signed URL to upload a file straight to the object store
---
The object store signed downloads only. `PresignedUploadStore` is a separate Protocol that `S3ObjectStore` implements,
and `threetears.agent.tools.upload` signs an upload under the verified customer (`presign_upload`) and checks a key a
client hands back (`require_own_upload`). Uploads sit under the reserved category `pending-uploads` and are temporary:
the tool that accepts one copies it through `stream_result_to_object_store`. The first consumer is the survey
product's `survey.upload_request` (SVY-1037).

Refusal of a wrong size, type or expiry is the backend's. The suite's S3 server does not check signatures, so the unit
tests prove what is signed; refusal itself was checked by hand against Garage 2.3 on 2026-12-16, and not yet on AWS.

## Consumer note
Nothing to change. `stream_result_to_object_store` now refuses the category `pending-uploads`. A pod that takes uploads
wires an `S3ObjectStore`, and its host decides what removes uploads nobody accepted.

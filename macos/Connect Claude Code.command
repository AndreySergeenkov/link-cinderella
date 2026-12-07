#!/bin/sh
set -eu
folder=$(CDPATH= cd -- "$(dirname "$0")" && pwd)
exec "$folder/link-cinderella" connect claude

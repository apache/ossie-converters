# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied.  See the License for the
# specific language governing permissions and limitations
# under the License.

"""Microsoft Fabric semantic view YAML <-> Apache Ossie, offline."""

from .from_fabric import fabric_to_ossie
from .issues import ConversionError, ConversionResult, Issue
from .model import FABRIC_VERSION, OSSIE_VERSION, dump_yaml, load_yaml
from .to_fabric import ossie_to_fabric

__version__ = "0.1.0"

__all__ = [
    "FABRIC_VERSION",
    "OSSIE_VERSION",
    "ConversionError",
    "ConversionResult",
    "Issue",
    "dump_yaml",
    "fabric_to_ossie",
    "load_yaml",
    "ossie_to_fabric",
]

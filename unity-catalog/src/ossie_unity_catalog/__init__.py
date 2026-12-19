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

"""Apache Ossie converter for Unity Catalog Open Source and Unity Ontology."""

from ossie_unity_catalog.client import UnityCatalogClient, deploy_bundle, pull_knowledge
from ossie_unity_catalog.convert import (
    convert_ossie_to_turtle,
    convert_ossie_to_unity_catalog,
    convert_unity_catalog_to_ossie,
)
from ossie_unity_catalog.errors import (
    ConversionError,
    ConversionWarning,
    Result,
    UnityCatalogApiError,
)
from ossie_unity_catalog.options import ConvertOptions
from ossie_unity_catalog.turtle import export_turtle, import_turtle

__all__ = [
    "ConversionError",
    "ConversionWarning",
    "ConvertOptions",
    "Result",
    "UnityCatalogApiError",
    "UnityCatalogClient",
    "convert_ossie_to_turtle",
    "convert_ossie_to_unity_catalog",
    "convert_unity_catalog_to_ossie",
    "deploy_bundle",
    "export_turtle",
    "import_turtle",
    "pull_knowledge",
]

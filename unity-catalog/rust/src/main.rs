// Licensed to the Apache Software Foundation (ASF) under one
// or more contributor license agreements.  See the NOTICE file
// distributed with this work for additional information
// regarding copyright ownership.  The ASF licenses this file
// to you under the Apache License, Version 2.0 (the
// "License"); you may not use this file except in compliance
// with the License.  You may obtain a copy of the License at
//
//   http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing,
// software distributed under the License is distributed on an
// "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
// KIND, either express or implied.  See the License for the
// specific language governing permissions and limitations
// under the License.

use std::path::PathBuf;
use std::process::ExitCode;

use clap::{Parser, Subcommand};
use ossie_unity_catalog::bundle::{read_bundle, write_bundle};
use ossie_unity_catalog::client::{deploy_bundle, UnityCatalogClient};
use ossie_unity_catalog::convert::{
    convert_ossie_to_unity_catalog, convert_unity_catalog_to_ossie,
};
use ossie_unity_catalog::options::ConvertOptions;
use ossie_unity_catalog::yaml_emit::dump_yaml;

#[derive(Parser)]
#[command(name = "ossie-unity-catalog")]
struct Cli {
    #[command(subcommand)]
    command: Command,
}

#[derive(Subcommand)]
enum Command {
    ToUnityCatalog {
        #[arg(short = 'i', long = "input")]
        input: PathBuf,
        #[arg(short = 'o', long = "output")]
        output: PathBuf,
        #[arg(long, default_value = "ossie")]
        catalog: String,
        #[arg(long)]
        schema: Option<String>,
        #[arg(long = "storage-location")]
        storage_location: Option<String>,
        #[arg(
            long = "include-dataset-tables",
            help = "Stub EXTERNAL dataset tables; requires --storage-location"
        )]
        include_dataset_tables: bool,
    },
    FromUnityCatalog {
        #[arg(short = 'i', long = "input")]
        input: PathBuf,
        #[arg(short = 'o', long = "output")]
        output: PathBuf,
        #[arg(
            long = "source-mode",
            default_value = "governed",
            help = "governed (default) or bypass-metric-view-governance"
        )]
        source_mode: String,
    },
    Deploy {
        #[arg(short = 'i', long = "input")]
        input: PathBuf,
        #[arg(long, default_value = "http://localhost:8080")]
        uri: String,
        #[arg(long)]
        token: Option<String>,
    },
}

fn main() -> ExitCode {
    let cli = Cli::parse();
    match run(cli) {
        Ok(()) => ExitCode::SUCCESS,
        Err(error) => {
            eprintln!("{error}");
            ExitCode::from(1)
        }
    }
}

fn run(cli: Cli) -> Result<(), String> {
    match cli.command {
        Command::ToUnityCatalog {
            input,
            output,
            catalog,
            schema,
            storage_location,
            include_dataset_tables,
        } => {
            let options = ConvertOptions {
                catalog,
                schema,
                storage_location,
                include_dataset_tables,
            };
            let (bundle, warnings) = convert_ossie_to_unity_catalog(&input, &options)
                .map_err(|error| error.to_string())?;
            write_bundle(&bundle, &output).map_err(|error| error.to_string())?;
            for warning in warnings.0 {
                eprintln!("{warning}");
            }
            Ok(())
        }
        Command::FromUnityCatalog {
            input,
            output,
            source_mode,
        } => {
            let (document, warnings) = convert_unity_catalog_to_ossie(&input, &source_mode)
                .map_err(|error| error.to_string())?;
            if let Some(parent) = output.parent() {
                std::fs::create_dir_all(parent).map_err(|error| error.to_string())?;
            }
            std::fs::write(&output, dump_yaml(&document)).map_err(|error| error.to_string())?;
            for warning in warnings.0 {
                eprintln!("{warning}");
            }
            Ok(())
        }
        Command::Deploy { input, uri, token } => {
            let bundle = read_bundle(&input).map_err(|error| error.to_string())?;
            let token = token.or_else(|| std::env::var("UC_TOKEN").ok());
            let client = UnityCatalogClient::new(&uri, token);
            deploy_bundle(&client, &bundle)
                .map(|_| ())
                .map_err(|error| error.to_string())
        }
    }
}

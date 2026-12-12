use clap::{Parser, Subcommand};

#[derive(Parser)]
#[command(name = "tsf", version, about = "Telegram Smart Forwarder Rust engine")]
struct Cli {
    #[command(subcommand)]
    command: Commands,
}

#[derive(Subcommand)]
enum Commands {
    Init {
        #[arg(long, default_value = "sqlite://data/tsf.db")]
        database_url: String,
    },
    Status,
}

#[tokio::main]
async fn main() -> anyhow::Result<()> {
    match Cli::parse().command {
        Commands::Init { database_url } => {
            if let Some(path) = database_url.strip_prefix("sqlite://") {
                if let Some(parent) = std::path::Path::new(path).parent() {
                    tokio::fs::create_dir_all(parent).await?;
                }
            }
            let pool = tsf_database::connect(&database_url).await?;
            tsf_database::migrate(&pool).await?;
            println!("Database initialized.");
        }
        Commands::Status => println!("Rust scaffold initialized; live adapters are not enabled."),
    }
    Ok(())
}

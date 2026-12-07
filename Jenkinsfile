pipeline{
    agent any

    environment{
        SECRET_KEY = credentials('steam_secret')
    }

    stages{
        stage("Setup"){
            steps{
                sh"""
                cat > .env << EOF
PORT=15000
SECRET_KEY=${SECRET_KEY}
BASE_URL=http://localhost:15000
GUIDE_CACHE_DAYS=7
STORE_CACHE_DAYS=3
EOF
                chmod 600 .env
                """
            }
        }
        stage("build"){
            steps{
                sh'docker compose build'
            }
            
        }
    }

}
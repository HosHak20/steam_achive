pipeline {
    agent any

    environment {
        SECRET_KEY = credentials('steam_secret')
    }

    stages {
        stage('Setup') {
            steps {
                sh '''
                cat > .env << EOF
PORT=15000
SECRET_KEY=${SECRET_KEY}
BASE_URL=http://localhost:15000
GUIDE_CACHE_DAYS=7
STORE_CACHE_DAYS=3
HLTB_CACHE_DAYS=30
GUIDE_SYNC_MAX_GAMES=3
GUIDE_MAX_ACHIEVEMENTS_PER_GAME=80
STEAM_API_DELAY=0.35
STORE_API_DELAY=0.5
EOF
                chmod 600 .env
                '''
            }
        }
        stage('Build') {
            steps {
                sh 'docker compose build'
            }
        }
        stage('Deploy') {
            steps {
                sh 'docker compose --env-file .env up -d --remove-orphans'
            }
        }
    }

    post {
        always {
            sh 'docker compose ps || true'
        }
    }
}

#!/bin/bash
# Bullet Adapt Engine - Dev Startup
# Starts both backend and frontend dev servers

echo "🚀 Starting Bullet Adapt Engine..."

# Start Python backend
echo "Starting backend on port 8420..."
cd "$(dirname "$0")/backend"
python3 -m uvicorn main:app --host 127.0.0.1 --port 8420 --reload &
BACKEND_PID=$!

# Wait for backend
sleep 2

# Start frontend dev server
echo "Starting frontend on port 5173..."
cd "$(dirname "$0")/frontend"
npm run dev &
FRONTEND_PID=$!

echo ""
echo "Backend:  http://localhost:8420"
echo "Frontend: http://localhost:5173"
echo ""
echo "For Electron: cd frontend && npm run electron:dev"
echo "Press Ctrl+C to stop all services"

trap "kill $BACKEND_PID $FRONTEND_PID 2>/dev/null; exit" INT TERM
wait

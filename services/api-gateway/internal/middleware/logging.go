package middleware

import (
	"encoding/json"
	"net/http"
	"os"
	"time"
)

var gatewayLogOut = os.Stdout

type responseWriterInterceptor struct {
	http.ResponseWriter
	statusCode int
	bytesWritten int64
}

func (w *responseWriterInterceptor) WriteHeader(code int) {
	w.statusCode = code
	w.ResponseWriter.WriteHeader(code)
}

func (w *responseWriterInterceptor) Write(b []byte) (int, error) {
	n, err := w.ResponseWriter.Write(b)
	w.bytesWritten += int64(n)
	return n, err
}

func (w *responseWriterInterceptor) Flush() {
	if flusher, ok := w.ResponseWriter.(http.Flusher); ok {
		flusher.Flush()
	}
}

// RequestLogger emits structured JSON log entries for each completed HTTP transaction.
func RequestLogger(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		start := time.Now()

		interceptor := &responseWriterInterceptor{
			ResponseWriter: w,
			statusCode:     http.StatusOK,
		}

		next.ServeHTTP(interceptor, r)

		duration := time.Since(start)

		reqID, _ := r.Context().Value(RequestIDKey).(string)
		userID, _ := r.Context().Value(UserIDKey).(string)

		level := "INFO"
		if interceptor.statusCode >= 500 {
			level = "ERROR"
		} else if interceptor.statusCode >= 400 {
			level = "WARN"
		}

		logEntry := map[string]interface{}{
			"timestamp":     time.Now().UTC().Format(time.RFC3339Nano),
			"level":         level,
			"service":       "api-gateway",
			"method":        r.Method,
			"path":          r.URL.Path,
			"status":        interceptor.statusCode,
			"duration_ms":   float64(duration.Microseconds()) / 1000.0,
			"bytes_written": interceptor.bytesWritten,
			"client_ip":     ExtractClientIP(r),
			"request_id":    reqID,
		}

		if userID != "" {
			logEntry["user_id"] = userID
		}

		if bytes, err := json.Marshal(logEntry); err == nil {
			_, _ = gatewayLogOut.Write(append(bytes, '\n'))
		}
	})
}

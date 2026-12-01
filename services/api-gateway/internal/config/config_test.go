package config

import (
	"strings"
	"testing"
)

func TestConfigValidate(t *testing.T) {
	devCfg := &Config{
		Environment:    "development",
		JWTSecret:      defaultDevJWTSecret,
		InternalSecret: defaultDevInternalSecret,
		RedisURL:       "redis://localhost:6379",
	}
	if err := devCfg.Validate(); err != nil {
		t.Fatalf("expected development config to pass validation, got %v", err)
	}

	badProd := &Config{
		Environment:    "production",
		JWTSecret:      defaultDevJWTSecret,
		InternalSecret: defaultDevInternalSecret,
		RedisURL:       "redis://localhost:6379",
	}
	err := badProd.Validate()
	if err == nil {
		t.Fatal("expected production validation error for default secrets and localhost redis")
	}
	for _, want := range []string{"JWT_SECRET", "INTERNAL_SHARED_SECRET", "REDIS_URL"} {
		if !strings.Contains(err.Error(), want) {
			t.Errorf("expected error to mention %s, got %v", want, err)
		}
	}

	goodProd := &Config{
		Environment:    "production",
		JWTSecret:      "prod-jwt-secret-with-at-least-32-characters-long",
		InternalSecret: "prod-internal-secret-16-plus",
		RedisURL:       "redis://redis:6379",
	}
	if err := goodProd.Validate(); err != nil {
		t.Fatalf("expected valid production config to pass, got %v", err)
	}
}

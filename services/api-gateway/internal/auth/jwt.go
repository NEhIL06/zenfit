package auth

import (
	"crypto/rsa"
	"crypto/x509"
	"encoding/base64"
	"encoding/json"
	"encoding/pem"
	"errors"
	"fmt"
	"math/big"
	"net/http"
	"os"
	"strings"
	"sync"
	"time"

	"github.com/golang-jwt/jwt/v5"
)

var (
	ErrMissingToken    = errors.New("missing authorization token")
	ErrInvalidToken    = errors.New("invalid or malformed authorization token")
	ErrExpiredToken    = errors.New("authorization token has expired")
	ErrUnsupportedAlgo = errors.New("unsupported token signing algorithm")
)

// UserClaims represents the standard and custom claims extracted from ZenFit JWTs.
type UserClaims struct {
	UserID string `json:"userId"`
	Email  string `json:"email,omitempty"`
	Role   string `json:"role,omitempty"`
	jwt.RegisteredClaims
}

// Validator validates JWT tokens using RS256 (asymmetric, static key or JWKS) with HS256 fallback.
type Validator struct {
	mu           sync.RWMutex
	rsaPublicKey *rsa.PublicKey
	jwksURL      string
	jwksKeys     map[string]*rsa.PublicKey
	httpClient   *http.Client
	hs256Secret  []byte
}

// NewValidator initializes a JWT validator. It attempts to load an RSA public key first;
// if not provided, it falls back to the symmetric HS256 secret.
func NewValidator(rsaKeyPEM, rsaKeyPath, hs256Secret string) (*Validator, error) {
	return NewValidatorWithJWKS(rsaKeyPEM, rsaKeyPath, "", hs256Secret)
}

// NewValidatorWithJWKS initializes a JWT validator with optional JWKS discovery fallback.
func NewValidatorWithJWKS(rsaKeyPEM, rsaKeyPath, jwksURL, hs256Secret string) (*Validator, error) {
	v := &Validator{
		jwksURL:     strings.TrimSpace(jwksURL),
		jwksKeys:    make(map[string]*rsa.PublicKey),
		httpClient:  &http.Client{Timeout: 3 * time.Second},
		hs256Secret: []byte(hs256Secret),
	}

	// 1. Try loading RSA public key from direct PEM string
	if strings.TrimSpace(rsaKeyPEM) != "" {
		pubKey, err := parseRSAPublicKey([]byte(rsaKeyPEM))
		if err != nil {
			return nil, fmt.Errorf("invalid JWT_PUBLIC_KEY PEM: %w", err)
		}
		v.rsaPublicKey = pubKey
		return v, nil
	}

	// 2. Try loading RSA public key from file path
	if strings.TrimSpace(rsaKeyPath) != "" {
		data, err := os.ReadFile(rsaKeyPath)
		if err != nil {
			return nil, fmt.Errorf("failed to read JWT_PUBLIC_KEY_PATH (%s): %w", rsaKeyPath, err)
		}
		pubKey, err := parseRSAPublicKey(data)
		if err != nil {
			return nil, fmt.Errorf("invalid RSA public key in %s: %w", rsaKeyPath, err)
		}
		v.rsaPublicKey = pubKey
		return v, nil
	}

	return v, nil
}

func (v *Validator) getRSAKey(kid string) (*rsa.PublicKey, error) {
	v.mu.RLock()
	if v.rsaPublicKey != nil {
		key := v.rsaPublicKey
		v.mu.RUnlock()
		return key, nil
	}
	if kid != "" {
		if key, ok := v.jwksKeys[kid]; ok {
			v.mu.RUnlock()
			return key, nil
		}
	} else if len(v.jwksKeys) == 1 {
		for _, key := range v.jwksKeys {
			v.mu.RUnlock()
			return key, nil
		}
	}
	jwksURL := v.jwksURL
	v.mu.RUnlock()

	if jwksURL == "" {
		return nil, errors.New("server has no RSA public key or JWKS_URL configured")
	}

	if err := v.refreshJWKS(); err != nil {
		return nil, err
	}

	v.mu.RLock()
	defer v.mu.RUnlock()
	if kid != "" {
		if key, ok := v.jwksKeys[kid]; ok {
			return key, nil
		}
		return nil, fmt.Errorf("RSA key id %q not found in JWKS", kid)
	}
	for _, key := range v.jwksKeys {
		return key, nil
	}
	return nil, errors.New("no usable RSA keys found in JWKS")
}

func (v *Validator) refreshJWKS() error {
	resp, err := v.httpClient.Get(v.jwksURL)
	if err != nil {
		return fmt.Errorf("failed to fetch JWKS from %s: %w", v.jwksURL, err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return fmt.Errorf("JWKS endpoint returned HTTP %d", resp.StatusCode)
	}

	var payload struct {
		Keys []struct {
			Kty string `json:"kty"`
			Kid string `json:"kid"`
			N   string `json:"n"`
			E   string `json:"e"`
		} `json:"keys"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&payload); err != nil {
		return fmt.Errorf("failed to decode JWKS response: %w", err)
	}

	parsed := make(map[string]*rsa.PublicKey)
	for i, k := range payload.Keys {
		if k.Kty != "RSA" || k.N == "" || k.E == "" {
			continue
		}
		nBytes, err := base64.RawURLEncoding.DecodeString(k.N)
		if err != nil {
			continue
		}
		eBytes, err := base64.RawURLEncoding.DecodeString(k.E)
		if err != nil {
			continue
		}
		n := new(big.Int).SetBytes(nBytes)
		e := new(big.Int).SetBytes(eBytes)
		if !e.IsInt64() {
			continue
		}
		keyID := k.Kid
		if keyID == "" {
			keyID = fmt.Sprintf("key-%d", i)
		}
		parsed[keyID] = &rsa.PublicKey{N: n, E: int(e.Int64())}
	}
	if len(parsed) == 0 {
		return errors.New("JWKS contained zero valid RSA public keys")
	}

	v.mu.Lock()
	v.jwksKeys = parsed
	v.mu.Unlock()
	return nil
}

// ValidateToken parses and validates a JWT token string, returning verified UserClaims.
func (v *Validator) ValidateToken(tokenStr string) (*UserClaims, error) {
	tokenStr = strings.TrimSpace(tokenStr)
	if tokenStr == "" {
		return nil, ErrMissingToken
	}

	claims := &UserClaims{}

	token, err := jwt.ParseWithClaims(tokenStr, claims, func(token *jwt.Token) (interface{}, error) {
		switch token.Method.(type) {
		case *jwt.SigningMethodRSA:
			kid, _ := token.Header["kid"].(string)
			return v.getRSAKey(kid)
		case *jwt.SigningMethodHMAC:
			if len(v.hs256Secret) == 0 {
				return nil, errors.New("server has no HMAC secret configured")
			}
			return v.hs256Secret, nil
		default:
			return nil, fmt.Errorf("%w: %s", ErrUnsupportedAlgo, token.Method.Alg())
		}
	})

	if err != nil {
		if errors.Is(err, jwt.ErrTokenExpired) {
			return nil, ErrExpiredToken
		}
		return nil, fmt.Errorf("%w: %v", ErrInvalidToken, err)
	}

	if !token.Valid {
		return nil, ErrInvalidToken
	}

	// Support 'sub' claim as fallback for UserID
	if claims.UserID == "" && claims.Subject != "" {
		claims.UserID = claims.Subject
	}

	if claims.UserID == "" {
		return nil, errors.New("token does not contain a valid userId or sub claim")
	}

	return claims, nil
}

// parseRSAPublicKey parses a PEM-encoded PKCS1 or PKIX RSA public key.
func parseRSAPublicKey(pemBytes []byte) (*rsa.PublicKey, error) {
	block, _ := pem.Decode(pemBytes)
	if block == nil {
		return nil, errors.New("failed to decode PEM block for RSA public key")
	}

	// Try standard PKIX (SubjectPublicKeyInfo)
	pub, err := x509.ParsePKIXPublicKey(block.Bytes)
	if err == nil {
		if rsaPub, ok := pub.(*rsa.PublicKey); ok {
			return rsaPub, nil
		}
	}

	// Try PKCS1
	rsaPub, err := x509.ParsePKCS1PublicKey(block.Bytes)
	if err == nil {
		return rsaPub, nil
	}

	return nil, errors.New("failed to parse RSA public key (tried PKIX and PKCS1)")
}

// Helper: GenerateToken creates a signed token for testing and mocking.
func GenerateTestToken(userID, role, email string, secret []byte, duration time.Duration) (string, error) {
	now := time.Now()
	claims := UserClaims{
		UserID: userID,
		Role:   role,
		Email:  email,
		RegisteredClaims: jwt.RegisteredClaims{
			Subject:   userID,
			IssuedAt:  jwt.NewNumericDate(now),
			ExpiresAt: jwt.NewNumericDate(now.Add(duration)),
			Issuer:    "zenfit-auth",
		},
	}

	token := jwt.NewWithClaims(jwt.SigningMethodHS256, claims)
	return token.SignedString(secret)
}

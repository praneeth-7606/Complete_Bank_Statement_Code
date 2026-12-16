# app/auth_router.py
from fastapi import APIRouter, HTTPException, status, Depends
from datetime import datetime
import logging
from pymongo.errors import DuplicateKeyError
from . import models
from . import auth_utils

router = APIRouter(prefix="/auth", tags=["Authentication"])
logger = logging.getLogger(__name__)


@router.post("/signup", response_model=models.TokenResponse, status_code=status.HTTP_201_CREATED)
async def signup(user_data: models.UserSignup):
    """Register a new user with email and password"""
    try:
        logger.info(f"Signup attempt for email: {user_data.email}")
        
        # Check if user already exists
        existing_user = await models.User.find_one(models.User.email == user_data.email)
        if existing_user:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Email already registered"
            )
        
        # Create new user
        hashed_password = auth_utils.get_password_hash(user_data.password)
        new_user = models.User(
            email=user_data.email,
            hashed_password=hashed_password,
            full_name=user_data.full_name,
            is_active=True,
            is_verified=False,
            created_at=datetime.utcnow()
        )
        
        await new_user.insert()
        logger.info(f"User created successfully: {new_user.email}")
        
        # Create tokens
        tokens = auth_utils.create_tokens_for_user(new_user)
        logger.info(f"Tokens created for user: {new_user.email}")
        
        return tokens
    except HTTPException:
        raise
    except DuplicateKeyError:
        # Two concurrent signups raced past the existence check.
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Email already registered"
        )
    except Exception:
        logger.exception("Signup error")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An error occurred during signup"
        )


@router.post("/login", response_model=models.TokenResponse)
async def login(credentials: models.UserLogin):
    """Login with email and password"""
    
    # Find user by email
    user = await models.User.find_one(models.User.email == credentials.email)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect email or password"
        )
    
    # All supported accounts authenticate with an email/password credential.
    if not user.hashed_password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This account does not have a password configured. Please contact support."
        )
    
    # Verify password
    if not auth_utils.verify_password(credentials.password, user.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect email or password"
        )
    
    # Check if user is active
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Account is inactive"
        )
    
    # Update last login
    user.last_login = datetime.utcnow()
    await user.save()
    
    # Create tokens
    tokens = auth_utils.create_tokens_for_user(user)
    
    return tokens


@router.post("/refresh", response_model=models.TokenResponse)
async def refresh_token(request: models.RefreshRequest):
    """Refresh access token using refresh token"""
    
    # Verify refresh token
    payload = auth_utils.verify_token(request.refresh_token, "refresh")
    if not payload:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid refresh token"
        )
    
    user_id = payload.get("sub")
    user = await models.User.find_one(models.User.user_id == user_id)
    
    if not user or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid refresh token"
        )

    if int(payload.get("ver", 0)) != int(getattr(user, "token_version", 0) or 0):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid refresh token"
        )
    
    # Create new tokens
    tokens = auth_utils.create_tokens_for_user(user)
    
    return tokens


@router.get("/me", response_model=models.UserResponse)
async def get_current_user_info(current_user: models.User = Depends(auth_utils.get_current_user)):
    """Get current authenticated user information"""
    
    return models.UserResponse(
        user_id=current_user.user_id,
        email=current_user.email,
        full_name=current_user.full_name,
        is_verified=current_user.is_verified,
        created_at=current_user.created_at
    )


@router.post("/logout")
async def logout(current_user: models.User = Depends(auth_utils.get_current_user)):
    """Logout current user and revoke all previously issued tokens."""
    current_user.token_version = int(getattr(current_user, "token_version", 0) or 0) + 1
    await current_user.save()
    return {"message": "Successfully logged out"}

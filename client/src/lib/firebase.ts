import { initializeApp } from "firebase/app";
import { getAuth, signInWithPopup, GoogleAuthProvider, signOut } from "firebase/auth";

const firebaseConfig = {
  apiKey: import.meta.env.VITE_FIREBASE_API_KEY || "AIzaSyD0PuSxGr7hUh4cpHagaFDKiWGTu_tjBIU",
  authDomain: `${import.meta.env.VITE_FIREBASE_PROJECT_ID || "genzion-ai"}.firebaseapp.com`,
  projectId: import.meta.env.VITE_FIREBASE_PROJECT_ID || "genzion-ai",
  storageBucket: `${import.meta.env.VITE_FIREBASE_PROJECT_ID || "genzion-ai"}.firebasestorage.app`,
  appId: import.meta.env.VITE_FIREBASE_APP_ID || "1:936601172271:web:200c358e1133352ce589da",
};

console.log('Firebase Config:', {
  apiKey: firebaseConfig.apiKey ? '✓ Set' : '✗ Missing',
  projectId: firebaseConfig.projectId || '✗ Missing',
  appId: firebaseConfig.appId ? '✓ Set' : '✗ Missing'
});

const app = initializeApp(firebaseConfig);
const auth = getAuth(app);
const provider = new GoogleAuthProvider();
provider.addScope('email');
provider.addScope('profile');

export const signInWithGoogle = async () => {
  try {
    const result = await signInWithPopup(auth, provider);
    console.log('Google sign-in successful:', result.user.email);
    return result;
  } catch (error) {
    console.error('Google sign-in error:', error);
    throw error;
  }
};

export const handleRedirectResult = () => {
  // No longer needed with popup, but keeping for compatibility
  return Promise.resolve(null);
};

export const signOutUser = () => {
  return signOut(auth);
};

export { auth };
